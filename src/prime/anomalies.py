"""Три правила аномалий ПРАЙМ.

Отчёт за дату D смотрит сутки D−1 по UTC. Порог — медиана того же
дня недели за четыре предыдущие недели, не фиксированное число строк.
Если день пропущен или неполон, бизнес-правила по нему не запускаются.
Пока инцидент открыт, повторное предупреждение не отправляется.
"""

import argparse
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median

from sqlalchemy import text

from prime.checks import check_period
from prime.config import get_engine
from prime.load import SET_UTC_SQL, period_bounds

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STORE_PATH = PROJECT_ROOT / "data" / "anomalies.sqlite"
LOG_PATH = PROJECT_ROOT / "data" / "prime.log"
WEEKS = 4
TIMES_USUAL = 3
RULES = ("cancellations", "revenue", "failed_share")

logger = logging.getLogger("prime.anomalies")

PAYMENTS_SQL = text(
    """
    select (paid_at at time zone 'UTC')::date as day,
           count(*)::int as payments,
           count(*) filter (where status = 'failed')::int as failed,
           coalesce(sum(amount) filter (where status = 'success'), 0) as revenue
    from prime.payments
    where paid_at >= :period_start
      and paid_at < :period_end
    group by 1
    """
)

CANCELLATIONS_SQL = text(
    """
    select (ended_at at time zone 'UTC')::date as day,
           count(*)::int as cancellations
    from prime.subscriptions
    where ended_at >= :period_start
      and ended_at < :period_end
    group by 1
    """
)


@dataclass(frozen=True)
class DayFacts:
    cancellations: int
    payments: int | None
    failed: int | None
    revenue: Decimal | None

    @property
    def failed_share(self) -> Decimal | None:
        if not self.payments:
            return None
        return Decimal(self.failed or 0) / Decimal(self.payments)


@dataclass(frozen=True)
class Incident:
    rule: str
    opened_on: date
    open: bool


class MemoryStore:
    """Память инцидентов для проверок без файла."""

    def __init__(self) -> None:
        self._rows: dict[str, Incident] = {}

    def get(self, rule: str) -> Incident | None:
        return self._rows.get(rule)

    def open(self, rule: str, day: date) -> None:
        self._rows[rule] = Incident(rule=rule, opened_on=day, open=True)

    def close(self, rule: str) -> None:
        current = self._rows.get(rule)
        if current is not None:
            self._rows[rule] = Incident(current.rule, current.opened_on, open=False)


class SqliteStore:
    def __init__(self, path: Path = STORE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        with sqlite3.connect(path) as conn:
            conn.execute(
                """
                create table if not exists incidents (
                    rule text primary key,
                    opened_on text not null,
                    open integer not null
                )
                """
            )

    def get(self, rule: str) -> Incident | None:
        with sqlite3.connect(self._path) as conn:
            row = conn.execute(
                "select rule, opened_on, open from incidents where rule = ?",
                (rule,),
            ).fetchone()
        if row is None:
            return None
        return Incident(row[0], date.fromisoformat(row[1]), bool(row[2]))

    def open(self, rule: str, day: date) -> None:
        with sqlite3.connect(self._path) as conn:
            conn.execute(
                """
                insert into incidents (rule, opened_on, open)
                values (?, ?, 1)
                on conflict(rule) do update set opened_on = excluded.opened_on, open = 1
                """,
                (rule, day.isoformat()),
            )

    def close(self, rule: str) -> None:
        with sqlite3.connect(self._path) as conn:
            conn.execute("update incidents set open = 0 where rule = ?", (rule,))


def comparable_days(day: date, weeks: int = WEEKS) -> list[date]:
    """Те же дни недели за предыдущие недели."""
    return [day - timedelta(days=7 * step) for step in range(1, weeks + 1)]


def business_rules_allowed(quality_passed: bool) -> bool:
    return quality_passed


def evaluate(
    day: date,
    facts: DayFacts,
    baseline: list[DayFacts],
    quality_ok: bool,
    store: MemoryStore | SqliteStore,
) -> list[str]:
    """Вернуть новые предупреждения. Повтор открытого инцидента не возвращается."""
    if not quality_ok:
        return []
    fired = {
        "cancellations": _above_usual(
            facts.cancellations,
            [item.cancellations for item in baseline],
        ),
        "revenue": _below_usual(
            facts.revenue,
            [item.revenue for item in baseline],
        ),
        "failed_share": _above_usual(
            facts.failed_share,
            [item.failed_share for item in baseline],
        ),
    }
    warnings = []
    for rule in RULES:
        message = _incident(rule, fired[rule], day, store)
        if message is not None:
            warnings.append(message)
    return warnings


def _above_usual(value: Decimal | int | None, baseline: list[Decimal | int | None]) -> bool:
    usual = _usual(baseline)
    if value is None or usual is None or usual <= 0:
        return False
    return Decimal(value) > usual * TIMES_USUAL


def _below_usual(value: Decimal | int | None, baseline: list[Decimal | int | None]) -> bool:
    usual = _usual(baseline)
    if value is None or usual is None or usual <= 0:
        return False
    return Decimal(value) < usual / TIMES_USUAL


def _usual(baseline: list[Decimal | int | None]) -> Decimal | None:
    points = [Decimal(item) for item in baseline if item is not None]
    if len(points) < 3:
        return None
    return Decimal(median(points))


def _incident(
    rule: str,
    fired: bool,
    day: date,
    store: MemoryStore | SqliteStore,
) -> str | None:
    current = store.get(rule)
    if fired:
        if current is not None and current.open:
            return None
        store.open(rule, day)
        return rule
    if current is not None and current.open:
        store.close(rule)
    return None


def day_quality_ok(day: date) -> bool:
    """День годится для бизнес-правил, если он не пропущен и не неполон."""
    report = check_period(day, day + timedelta(days=1))
    by_code = {item.code: item.passed for item in report.checks}
    if not by_code.get("calendar_gap", False):
        return False
    if not by_code.get("day_completeness", False):
        return False
    return report.revenue_by_day.get(day) is not None


def load_facts(day: date) -> tuple[DayFacts, list[DayFacts]]:
    """Факты дня и четырёх предыдущих таких же дней недели."""
    baseline_days = comparable_days(day)
    start, _ = period_bounds(min(baseline_days), day)
    _, end = period_bounds(day, day + timedelta(days=1))
    params = {"period_start": start, "period_end": end}
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(SET_UTC_SQL)
        payments = {
            row["day"]: row
            for row in conn.execute(PAYMENTS_SQL, params).mappings()
        }
        cancellations = {
            row["day"]: int(row["cancellations"])
            for row in conn.execute(CANCELLATIONS_SQL, params).mappings()
        }
    return _facts(day, payments, cancellations), [
        _facts(item, payments, cancellations) for item in baseline_days
    ]


def _facts(day: date, payments: dict, cancellations: dict) -> DayFacts:
    row = payments.get(day)
    if row is None:
        return DayFacts(
            cancellations=cancellations.get(day, 0),
            payments=None,
            failed=None,
            revenue=None,
        )
    return DayFacts(
        cancellations=cancellations.get(day, 0),
        payments=int(row["payments"]),
        failed=int(row["failed"]),
        revenue=Decimal(str(row["revenue"])),
    )


@dataclass(frozen=True)
class AnomalyRun:
    data_day: date
    quality_ok: bool
    warnings: list[str]


def run_report(report_date: date, store: MemoryStore | SqliteStore | None = None) -> AnomalyRun:
    """Правила за сутки перед датой отчёта."""
    data_day = report_date - timedelta(days=1)
    quality_ok = day_quality_ok(data_day)
    if not quality_ok:
        return AnomalyRun(data_day, False, [])
    facts, baseline = load_facts(data_day)
    box = store if store is not None else SqliteStore()
    return AnomalyRun(data_day, True, evaluate(data_day, facts, baseline, True, box))


def _parse_day(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("день задаётся как YYYY-MM-DD") from exc


def configure_log(path: Path = LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if any(isinstance(handler, logging.FileHandler) for handler in logger.handlers):
        return
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Правила аномалий за сутки перед датой отчёта.")
    parser.add_argument("--date", required=True, type=_parse_day, help="дата отчёта, UTC")
    args = parser.parse_args(argv)
    configure_log()
    print(f"report_date={args.date.isoformat()}")
    try:
        result = run_report(args.date)
    except Exception as exc:
        logger.error("Аномалии не посчитаны: %s", exc.__class__.__name__)
        print("quality=fail")
        print("Бизнес-правила не запускались.")
        return 0
    print(f"data_day={result.data_day.isoformat()}")
    if not result.quality_ok:
        print("quality=fail")
        print("Бизнес-правила не запускались.")
        return 0
    print("quality=ok")
    if result.warnings:
        print("warnings=" + ",".join(result.warnings))
    else:
        print("warnings=none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
