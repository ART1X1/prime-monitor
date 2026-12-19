"""Три правила аномалий ПРАЙМ.

Отчёт за дату D смотрит сутки D−1 по UTC. По умолчанию сравниваем
с медианой этого дня недели за предыдущие четыре недели.
Если день пропущен или неполон, бизнес-правила по нему не запускаются.
Пока инцидент открыт, повторное предупреждение не отправляется.
"""

import argparse
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median

from sqlalchemy import text

from prime.checks import REFERENCE_DAYS, check_period
from prime.config import get_engine, load_settings, prepare_source
from prime.load import period_bounds

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STORE_PATH = PROJECT_ROOT / "data" / "anomalies.sqlite"
LOG_PATH = PROJECT_ROOT / "data" / "prime.log"
RULES = ("cancellations", "revenue", "failed_share")

logger = logging.getLogger("prime.anomalies")

PAYMENTS_SQL = text(
    """
    with attempts as (
        select (paid_at at time zone 'UTC')::date as day,
               extract(hour from paid_at at time zone 'UTC') as hour_utc,
               payment_id, amount, status,
               count(*) over (partition by payment_id) as copies
        from payments
        where paid_at >= :period_start and paid_at < :period_end
    )
    select day,
           count(*) as payments,
           count(*) filter (where status = 'failed') as failed,
           coalesce(sum(amount) filter (where status = 'success'), 0) as revenue,
           count(distinct hour_utc) as hours,
           max(hour_utc) - min(hour_utc) as span
    from attempts
    group by day
    having max(copies) = 1
       and count(*) = count(*) filter (
           where payment_id is not null and amount > 0
             and status in ('success', 'failed', 'refunded')
       )
    """
)

CANCELLATIONS_SQL = text(
    """
    select (s.ended_at at time zone 'UTC')::date as day,
           coalesce(nullif(trim(c.acquisition_channel::text), ''), 'без канала') as channel,
           count(distinct s.subscription_id) as cancellations
    from subscriptions s
    left join clients c on c.client_id = s.owner_client_id
    where s.ended_at >= :period_start and s.ended_at < :period_end
    group by 1, 2
    """
)


@dataclass(frozen=True)
class DayFacts:
    cancellations: int
    payments: int | None
    unsuccessful: int | None  # Только failed. Имя поля сохранено для совместимости.
    revenue: Decimal | None
    channels: dict[str, int] | None = None
    hours: int | None = None
    span: int | None = None

    @property
    def failed_share(self) -> Decimal | None:
        """Доля отказов среди всех попыток. Возвраты входят только в знаменатель."""
        if not self.payments or self.unsuccessful is None:
            return None
        if not 0 <= self.unsuccessful <= self.payments:
            return None
        return Decimal(self.unsuccessful) / Decimal(self.payments)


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
        self.events = []

    def get(self, rule: str, day: date) -> IncidentDay | None:
        return self._rows.get((rule, day))

    def save(self, rule: str, day: date, fired: bool, warned: bool) -> None:
        self._rows[(rule, day)] = IncidentDay(rule, day, fired, warned)


class SqliteStore:
    def __init__(self, path: Path = STORE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        with closing(sqlite3.connect(path)) as conn, conn:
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
        with closing(sqlite3.connect(self._path)) as conn, conn:
            row = conn.execute(
                "select rule, day, fired, warned from incident_days where rule = ? and day = ?",
                (rule, day.isoformat()),
            ).fetchone()
        if row is None:
            return None
        return IncidentDay(row[0], date.fromisoformat(row[1]), bool(row[2]), bool(row[3]))

    def save(self, rule: str, day: date, fired: bool, warned: bool) -> None:
        with closing(sqlite3.connect(self._path)) as conn, conn:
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


def comparable_days(day: date, weeks: int | None = None) -> list[date]:
    """Те же дни недели за предыдущие недели."""
    if weeks is None:
        weeks = load_settings().alert_weeks
    return [day - timedelta(days=7 * step) for step in range(1, weeks + 1)]


def business_rules_allowed(quality_passed: bool) -> bool:
    return quality_passed


def evaluate(
    day: date,
    facts: DayFacts,
    baseline: list[DayFacts],
    quality_ok: bool,
    store: MemoryStore | SqliteStore,
    *,
    allowed_rules=RULES,
) -> list[str]:
    """Проверить сутки и вернуть только новые предупреждения."""
    if not quality_ok or not facts.payments:
        return []

    multiplier = load_settings().alert_multiplier
    baseline = [row for row in baseline if row.payments]
    warnings = []
    for rule in allowed_rules:
        value = getattr(facts, rule)
        history = [getattr(row, rule) for row in baseline]
        usual = _usual(history)
        if value is None or usual is None or usual <= 0:
            continue

        if rule == "revenue":
            threshold = usual / multiplier
            fired = value < threshold
        else:
            threshold = usual * multiplier
            fired = value > threshold

        reason = _reason(rule, facts, value, usual, threshold) if fired else ""
        if fired and isinstance(store, MemoryStore):
            event = {
                "data_date": day.isoformat(), "rule": rule,
                "value": float(value), "threshold": float(threshold),
                "baseline": float(usual), "detail": reason,
            }
            if rule == "cancellations" and facts.channels and value:
                largest = max(facts.channels.values())
                event["leading_channels"] = sorted(k for k, v in facts.channels.items() if v == largest)
                event["leading_channel_share"] = largest / value
            store.events.append(event)
        message = _incident(rule, fired, day, store, reason)
        if message is not None:
            warnings.append(message)
    return warnings


def _usual(baseline: list[Decimal | int | None]) -> Decimal | None:
    points = [Decimal(item) for item in baseline if item is not None]
    if len(points) < 3:
        return None
    return Decimal(median(points))


def _reason(rule, facts, value, usual, threshold):
    if rule == "failed_share":
        return (
            f"Выросла доля неуспешных оплат (только отказы) до {value:.2%} "
            f"({facts.unsuccessful} из {facts.payments} попыток). "
            f"Медиана {usual:.2%}, порог {threshold:.2%}. "
            "Проверьте причины отказов при списании."
        )
    if rule == "revenue":
        return (
            f"Снизилась выручка до {value:.2f} ₽. "
            f"Медиана {usual:.2f} ₽, порог {threshold:.2f} ₽. "
            "Проверьте число успешных платежей и средний платёж."
        )

    message = (
        f"Участились отмены подписок — {value} за сутки. "
        f"Медиана {usual}, порог {threshold}."
    )
    if facts.channels and value:
        largest = max(facts.channels.values())
        leaders = sorted(name for name, count in facts.channels.items() if count == largest)
        if len(leaders) == 1:
            message += f" Больше всего отмен в группе «{leaders[0]}» — {largest} ({largest / value:.1%})."
        else:
            message += f" По {largest} отмен в группах «" + "», «".join(leaders) + "»."
    return message + " Проверьте условия продления по каналам привлечения."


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
    # Даты могут запрашивать в любом порядке. Проверяем журнал уже обработанных дней.
    for other_day in (day - timedelta(days=1), day + timedelta(days=1)):
        neighbor = store.get(rule, other_day)
        if neighbor is not None and neighbor.fired:
            store.save(rule, day, True, False)
            return None
    store.save(rule, day, True, True)
    return reason


def day_quality_ok(day: date) -> bool:
    report = check_period(day, day + timedelta(days=1))
    passed = {item.code for item in report.checks if item.passed}
    required = {
        "calendar_gap", "day_completeness", "payment_id_unique",
        "exact_duplicates", "conflicting_records", "amount_and_status",
        "revenue_matches_source",
    }
    return required.issubset(passed) and report.revenue_by_day.get(day) is not None


def _facts_between(start: date, end: date) -> dict[date, DayFacts]:
    """Дневные суммы и количество отмен по каналам за интервал UTC [start, end)."""
    period_start, period_end = period_bounds(start, end)
    params = {"period_start": period_start, "period_end": period_end}
    engine = get_engine()
    try:
        with engine.connect() as conn:
            prepare_source(conn)
            payments = conn.execute(PAYMENTS_SQL, params).mappings().all()
            cancellations = conn.execute(CANCELLATIONS_SQL, params).mappings().all()
    finally:
        engine.dispose()

    channels_by_day = {}
    for row in cancellations:
        channels = channels_by_day.setdefault(row["day"], {})
        channels[row["channel"]] = int(row["cancellations"])

    facts = {}
    for row in payments:
        day = row["day"]
        channels = channels_by_day.get(day, {})
        facts[day] = DayFacts(
            cancellations=sum(channels.values()),
            payments=int(row["payments"]),
            unsuccessful=int(row["failed"]),
            revenue=Decimal(str(row["revenue"])),
            channels=channels,
            hours=int(row["hours"]),
            span=int(row["span"]),
        )
    return facts


def _series_quality(day: date, facts_by_day: dict[date, DayFacts]) -> bool:
    """Сравниваем число попыток, число часов и размах часов с предыдущими днями."""
    facts = facts_by_day.get(day)
    if facts is None or not facts.payments:
        return False

    earlier = []
    for offset in range(1, REFERENCE_DAYS + 1):
        previous = facts_by_day.get(day - timedelta(days=offset))
        if previous is not None and previous.payments:
            earlier.append(previous)

    for field in ("payments", "hours", "span"):
        value = getattr(facts, field)
        values = [getattr(row, field) for row in earlier]
        values = [number for number in values if number is not None]
        if values and value is not None and value <= median(values) / 2:
            return False
    return True


def _valid_days(start, end):
    first = start - timedelta(weeks=load_settings().alert_weeks)
    raw = _facts_between(first - timedelta(days=REFERENCE_DAYS), end)
    return {
        day: facts for day, facts in raw.items()
        if first <= day < end and _series_quality(day, raw)
    }


def _baseline(day, valid):
    return [valid[d] for d in comparable_days(day) if d in valid]


def load_facts(day: date):
    valid = _valid_days(day, day + timedelta(days=1))
    return valid.get(day), _baseline(day, valid)


@dataclass(frozen=True)
class AnomalyRun:
    data_day: date
    quality_ok: bool
    warnings: list[str]


def count_alerts(start: date, end: date) -> int:
    """Прогон истории в памяти, без изменения журнала предупреждений."""
    valid = _valid_days(start, end)
    store = MemoryStore()
    alerts = 0
    day = start
    while day < end:
        if day in valid:
            warnings = evaluate(day, valid[day], _baseline(day, valid), True, store)
            alerts += len(warnings)
        day += timedelta(days=1)
    return alerts


def run_report(report_date: date, store: MemoryStore | SqliteStore | None = None, *, quality_ok=None, subscriptions_ok=True) -> AnomalyRun:
    """Правила за сутки перед утренним отчётом."""
    data_day = report_date - timedelta(days=1)
    if not (day_quality_ok(data_day) if quality_ok is None else quality_ok):
        return AnomalyRun(data_day, False, [])
    facts, baseline = load_facts(data_day)
    if facts is None:
        return AnomalyRun(data_day, False, [])
    box = store if store is not None else SqliteStore()
    warnings = evaluate(data_day, facts, baseline, True, box,
                        allowed_rules=RULES if subscriptions_ok else ("revenue", "failed_share"))
    return AnomalyRun(data_day, True, warnings)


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
        print("Не удалось загрузить данные. Правила не запускались.")
        return 1
    print(f"data_day={result.data_day.isoformat()}")
    if not result.quality_ok:
        print("quality=fail")
        print("Проверьте полноту дня, повторы платежей, суммы и статусы. Бизнес-правила пропущены.")
        return 0
    print("quality=ok")
    if result.warnings:
        print("warnings=" + "\n".join(result.warnings))
    else:
        print("warnings=none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
