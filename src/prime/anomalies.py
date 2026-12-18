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
           count(*) filter (where status <> 'success')::int as unsuccessful,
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
    unsuccessful: int | None
    revenue: Decimal | None

    @property
    def failed_share(self) -> Decimal | None:
        """Неуспешные попытки / все попытки. Неуспешные — всё, что не success."""
        if not self.payments:
            return None
        return Decimal(self.unsuccessful or 0) / Decimal(self.payments)


@dataclass(frozen=True)
class IncidentDay:
    rule: str
    day: date
    fired: bool
    warned: bool


class MemoryStore:
    """История инцидентов: отдельная запись на правило и дату."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, date], IncidentDay] = {}

    def get(self, rule: str, day: date) -> IncidentDay | None:
        return self._rows.get((rule, day))

    def save(self, rule: str, day: date, fired: bool, warned: bool) -> None:
        self._rows[(rule, day)] = IncidentDay(rule, day, fired, warned)


class SqliteStore:
    def __init__(self, path: Path = STORE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        with sqlite3.connect(path) as conn:
            conn.execute(
                """
                create table if not exists incident_days (
                    rule text not null,
                    day text not null,
                    fired integer not null,
                    warned integer not null,
                    primary key (rule, day)
                )
                """
            )

    def get(self, rule: str, day: date) -> IncidentDay | None:
        with sqlite3.connect(self._path) as conn:
            row = conn.execute(
                "select rule, day, fired, warned from incident_days where rule = ? and day = ?",
                (rule, day.isoformat()),
            ).fetchone()
        if row is None:
            return None
        return IncidentDay(row[0], date.fromisoformat(row[1]), bool(row[2]), bool(row[3]))

    def save(self, rule: str, day: date, fired: bool, warned: bool) -> None:
        with sqlite3.connect(self._path) as conn:
            conn.execute(
                """
                insert into incident_days (rule, day, fired, warned)
                values (?, ?, ?, ?)
                on conflict(rule, day) do update set
                    fired = excluded.fired,
                    warned = incident_days.warned or excluded.warned
                """,
                (rule, day.isoformat(), int(fired), int(warned)),
            )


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
    checks = {
        "cancellations": (
            _above_usual(facts.cancellations, [item.cancellations for item in baseline]),
            _reason("отмены подписок", facts.cancellations, [item.cancellations for item in baseline], above=True),
        ),
        "revenue": (
            _below_usual(facts.revenue, [item.revenue for item in baseline]),
            _reason("выручка", facts.revenue, [item.revenue for item in baseline], above=False),
        ),
        "failed_share": (
            _above_usual(facts.failed_share, [item.failed_share for item in baseline]),
            _reason("доля неуспешных оплат", facts.failed_share, [item.failed_share for item in baseline], above=True),
        ),
    }
    warnings = []
    for rule in RULES:
        fired, reason = checks[rule]
        message = _incident(rule, fired, day, store, reason)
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


def _reason(name: str, value, baseline, *, above: bool) -> str:
    usual = _usual(baseline)
    if usual is None:
        return name
    threshold = usual * TIMES_USUAL if above else usual / TIMES_USUAL
    sign = "×" if above else "/"
    return (
        f"{name}: {value} при пороге {threshold} "
        f"(медиана того же дня недели {usual} {sign} {TIMES_USUAL})"
    )


def _incident(
    rule: str,
    fired: bool,
    day: date,
    store: MemoryStore | SqliteStore,
    reason: str,
) -> str | None:
    already = store.get(rule, day)
    if already is not None and already.warned:
        return None
    if not fired:
        store.save(rule, day, False, False)
        return None
    previous = store.get(rule, day - timedelta(days=1))
    if previous is not None and previous.fired:
        store.save(rule, day, True, False)
        return None
    store.save(rule, day, True, True)
    return reason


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
            unsuccessful=None,
            revenue=None,
        )
    return DayFacts(
        cancellations=cancellations.get(day, 0),
        payments=int(row["payments"]),
        unsuccessful=int(row["unsuccessful"]),
        revenue=Decimal(str(row["revenue"])),
    )


@dataclass(frozen=True)
class AnomalyRun:
    data_day: date
    quality_ok: bool
    warnings: list[str]


def count_alerts(start: date, end: date) -> int:
    """Сколько новых предупреждений за [start, end).

    Один запрос к базе на весь интервал. День без платежей или тоньше
    половины обычного объёма не запускает правила. Порог тот же, трёхкратный.
    """
    lookback = start - timedelta(days=WEEKS * 7)
    facts_by_day = _facts_between(lookback, end)
    store = MemoryStore()
    alerts = 0
    day = start
    while day < end:
        facts = facts_by_day.get(day, DayFacts(0, None, None, None))
        baseline = [
            facts_by_day.get(item, DayFacts(0, None, None, None))
            for item in comparable_days(day)
        ]
        alerts += len(evaluate(day, facts, baseline, _series_quality(day, facts_by_day), store))
        day += timedelta(days=1)
    return alerts


def _facts_between(start: date, end: date) -> dict[date, DayFacts]:
    period_start, period_end = period_bounds(start, end)
    params = {"period_start": period_start, "period_end": period_end}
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
    days = set(payments) | set(cancellations)
    return {day: _facts(day, payments, cancellations) for day in days}


def _series_quality(day: date, facts_by_day: dict[date, DayFacts]) -> bool:
    facts = facts_by_day.get(day)
    if facts is None or facts.payments is None:
        return False
    earlier = [
        item.payments
        for offset in range(1, 29)
        if (item := facts_by_day.get(day - timedelta(days=offset))) is not None
        and item.payments is not None
    ]
    if len(earlier) < 7:
        return True
    usual = Decimal(median(earlier))
    return Decimal(facts.payments) > usual / 2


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
    parser.add_argument("--date", type=_parse_day, help="дата отчёта, UTC")
    parser.add_argument("--scan-from", type=_parse_day, help="первый день прогона истории, UTC")
    parser.add_argument("--scan-to", type=_parse_day, help="день после последнего, UTC")
    args = parser.parse_args(argv)
    configure_log()
    if args.scan_from and args.scan_to:
        print(f"alerts={count_alerts(args.scan_from, args.scan_to)}")
        return 0
    if args.date is None:
        parser.error("нужна --date или пара --scan-from и --scan-to")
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
