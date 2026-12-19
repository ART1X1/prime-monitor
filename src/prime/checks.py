"""Проверки качества платежей и сессий ПРАЙМ.

Сутки те же, что у загрузки: UTC, полуоткрытый интервал.
Объём и полнота по часам сравниваются с медианой предыдущих 28 суток,
а не с абсолютным числом строк. Пропущенный или неполный день не
превращается в нулевую выручку: для него выручка недоступна.
"""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import median

from sqlalchemy import text
from sqlalchemy.engine import Connection

from prime.config import get_engine, prepare_source
from prime.load import (
    PAYMENTS_SQL,
    _as_utc_text,
    _payment_row,
    _public_db_error,
    period_bounds,
)

KNOWN_STATUSES = frozenset({"success", "failed", "refunded"})
# Доля от обычного уровня. Половина медианы и ниже — день неполный.
VOLUME_RATIO = 0.5
REFERENCE_DAYS = 28


@dataclass(frozen=True)
class Payment:
    payment_id: str
    subscription_id: str
    paid_at: datetime
    amount: Decimal
    status: str

    def identity(self) -> tuple[str, str, str, str, str]:
        return (
            self.payment_id,
            self.subscription_id,
            _as_utc_text(self.paid_at),
            format(self.amount, "f"),
            self.status,
        )


@dataclass(frozen=True)
class DayStat:
    day: date
    payments: int
    hours: int
    min_hour: int | None
    max_hour: int | None

    @property
    def span(self) -> int | None:
        if self.min_hour is None or self.max_hour is None:
            return None
        return self.max_hour - self.min_hour


@dataclass(frozen=True)
class Check:
    code: str
    passed: bool
    checks: str
    on_error: str
    detail: str


@dataclass(frozen=True)
class Report:
    checks: list[Check]
    revenue_by_day: dict[date, Decimal | None]


DAILY_SQL = text(
    """
    select (paid_at at time zone 'UTC')::date as day,
           count(*)::int as payments,
           count(distinct extract(hour from paid_at at time zone 'UTC'))::int as hours,
           min(extract(hour from paid_at at time zone 'UTC'))::int as min_hour,
           max(extract(hour from paid_at at time zone 'UTC'))::int as max_hour
    from payments
    where paid_at >= :period_start
      and paid_at < :period_end
    group by 1
    order by 1
    """
)

SESSIONS_SQL = text(
    """
    select count(*) filter (where ended_at < started_at)::int as invalid_sessions,
           count(*) filter (where ended_at >= started_at)::int as valid_sessions
    from service_usage
    where started_at >= :period_start
      and started_at < :period_end
    """
)

SOURCE_REVENUE_SQL = text(
    """
    select coalesce(sum(amount), 0) as revenue
    from payments
    where paid_at >= :period_start
      and paid_at < :period_end
      and status = 'success'
    """
)

JOINED_REVENUE_SQL = text(
    """
    select coalesce(sum(p.amount), 0) as revenue
    from payments p
    join subscriptions s on s.subscription_id = p.subscription_id
    where p.paid_at >= :period_start
      and p.paid_at < :period_end
      and p.status = 'success'
    """
)


def calendar_days(start: date, end: date) -> list[date]:
    days: list[date] = []
    day = start
    while day < end:
        days.append(day)
        day += timedelta(days=1)
    return days


def assess(
    days: list[date],
    payments: list[Payment],
    reference: list[DayStat],
    invalid_sessions: int,
    valid_sessions: int,
    source_revenue: Decimal,
    joined_revenue: Decimal,
) -> Report:
    """Собрать результаты проверок и выручку по дням.

    Выручка дня — None, когда день пропущен или неполон.
    Точные копии платежа в эту сумму входят один раз.
    """
    by_day = _group_days(payments)
    exact_extra = _exact_extra_copies(payments)
    conflict_id_set = _conflict_ids(payments)
    conflicts = len(conflict_id_set)
    similar = _similar_group_count(payments)
    amounts = _bad_amount_count(payments)
    statuses = _bad_status_count(payments)

    missing = [day for day in days if day not in by_day]
    incomplete = {
        day: reason
        for day, reason in (
            (day, _incomplete_reason(by_day[day], reference))
            for day in days
            if day in by_day
        )
        if reason is not None
    }
    revenue_by_day = {
        day: _day_revenue(day, by_day.get(day, []), conflict_id_set, missing, incomplete)
        for day in days
    }

    checks = [
        _exact_check(exact_extra),
        _conflict_check(conflicts),
        _similar_check(similar),
        _calendar_check(days, missing, valid_sessions),
        _completeness_check(incomplete, reference, present_days=len(by_day)),
        _unique_check(exact_extra, conflicts),
        _amount_status_check(amounts, statuses),
        _session_check(invalid_sessions),
        _revenue_match_check(source_revenue, joined_revenue, revenue_by_day),
        _unavailable_check(revenue_by_day, missing, incomplete),
    ]
    return Report(checks=checks, revenue_by_day=revenue_by_day)


def check_period(start: date, end: date) -> Report:
    """Проверить период в учебной базе. Границы те же, что у загрузки."""
    period_start, period_end = period_bounds(start, end)
    ref_start, _ = period_bounds(start - timedelta(days=REFERENCE_DAYS), start)
    params = {"period_start": period_start, "period_end": period_end}
    ref_params = {"period_start": ref_start, "period_end": period_start}
    try:
        engine = get_engine()
        with engine.connect() as conn:
            prepare_source(conn)
            payments = _load_payments(conn, params)
            reference = _load_day_stats(conn, ref_params)
            sessions = conn.execute(SESSIONS_SQL, params).mappings().one()
            source_revenue = _money(conn.execute(SOURCE_REVENUE_SQL, params).scalar())
            joined_revenue = _money(conn.execute(JOINED_REVENUE_SQL, params).scalar())
    except Exception as exc:
        raise _public_db_error(exc) from None

    return assess(
        calendar_days(start, end),
        payments,
        reference,
        int(sessions["invalid_sessions"]),
        int(sessions["valid_sessions"]),
        source_revenue,
        joined_revenue,
    )


@dataclass(frozen=True)
class CheckedDay:
    payments: list[Payment]
    report: Report
    sessions: int | None
    week_sessions: int | None = None


def session_counts(conn, start, params):
    # Один и тот же usage_id может встретиться в разные дни недели.
    sql = text("""
        with events as (
            select (started_at at time zone 'UTC')::date as day,
                   usage_id, ended_at > started_at as valid, ended_at < started_at as invalid
            from service_usage
            where started_at >= :period_start and started_at < :period_end
        ), numbered as (
            select *, (day - cast(:start_day as date)) / 7 as week_number from events
        )
        select day, week_number,
               count(*) filter (where invalid) as invalid,
               count(distinct usage_id) filter (where valid) as valid
        from numbered
        group by grouping sets ((day), (week_number))
    """)
    days, weeks = {}, {}
    for row in conn.execute(sql, {**params, "start_day": start}):
        if row.day is None:
            weeks[row.week_number] = int(row.valid)
        else:
            days[row.day] = (int(row.invalid), int(row.valid))
    return days, weeks


def check_daily_periods(start: date, end: date, *, engine, payments_only=False):
    lo, hi = period_bounds(start, end)
    params = {"period_start": lo, "period_end": hi}
    ref_lo, _ = period_bounds(start - timedelta(days=REFERENCE_DAYS), start)
    with engine.connect() as conn:
        prepare_source(conn)
        payments = _load_payments(conn, params)
        reference = _load_day_stats(conn, {"period_start": ref_lo, "period_end": hi})
        joined = dict(conn.execute(text("""
            select (p.paid_at at time zone 'UTC')::date as day, coalesce(sum(p.amount), 0)
            from payments p join subscriptions s on s.subscription_id = p.subscription_id
            where p.paid_at >= :period_start and p.paid_at < :period_end and p.status = 'success'
            group by 1
        """), params).all())
        source = dict(conn.execute(text("""
            select (paid_at at time zone 'UTC')::date as day, coalesce(sum(amount), 0)
            from payments where paid_at >= :period_start and paid_at < :period_end
            and status = 'success' group by 1
        """), params).all())
        sessions, weeks = {}, {}
        if not payments_only:
            sessions, weeks = session_counts(conn, start, params)
    by_day = _group_days(payments)
    conflicts = _conflict_ids(payments)
    result = {}
    for day in calendar_days(start, end):
        rows = by_day.get(day, [])
        ref = [item for item in reference if day - timedelta(days=REFERENCE_DAYS) <= item.day < day]
        invalid, valid = sessions.get(day, (0, 0))
        quality = assess([day], rows, ref, invalid, valid,
                         source.get(day, Decimal(0)), joined.get(day, Decimal(0)))
        missing_id = any(item.payment_id == "None" or not item.payment_id for item in rows)
        quality.checks.append(Check("payment_id_present", not missing_id,
            "Наличие payment_id", "Исключить затронутые сутки.",
            "Есть платежи без идентификатора." if missing_id else "Все идентификаторы заполнены."))
        cross_day = {item.payment_id for item in rows if item.payment_id in conflicts}
        quality.checks.append(Check("cross_day_conflicts", not cross_day,
            "Уникальность payment_id во всём окне", "Исключить затронутые сутки.",
            f"Конфликтующих id в окне: {len(cross_day)}."))
        result[day] = CheckedDay(rows, quality, valid if not payments_only else None,
                                 weeks.get((day - start).days // 7))
    return result


def _load_payments(conn: Connection, params: dict[str, datetime]) -> list[Payment]:
    rows = []
    for raw in conn.execute(PAYMENTS_SQL, params).mappings():
        # Не округляем и не отбрасываем плохие строки до проверки качества.
        payment_id = str(raw["payment_id"])
        subscription_id = str(raw["subscription_id"])
        paid_at = raw["paid_at"]
        if paid_at.tzinfo is None:
            paid_at = paid_at.replace(tzinfo=timezone.utc)
        amount = raw["amount"] if raw["amount"] is not None else "NaN"
        status = str(raw["status"])
        rows.append(
            Payment(
                payment_id=payment_id,
                subscription_id=subscription_id,
                paid_at=paid_at.astimezone(timezone.utc),
                amount=Decimal(amount),
                status=status,
            )
        )
    return rows


def _load_day_stats(conn: Connection, params: dict[str, datetime]) -> list[DayStat]:
    stats = []
    for row in conn.execute(DAILY_SQL, params).mappings():
        stats.append(
            DayStat(
                day=row["day"],
                payments=int(row["payments"]),
                hours=int(row["hours"]),
                min_hour=None if row["min_hour"] is None else int(row["min_hour"]),
                max_hour=None if row["max_hour"] is None else int(row["max_hour"]),
            )
        )
    return stats


def _group_days(payments: list[Payment]) -> dict[date, list[Payment]]:
    grouped: dict[date, list[Payment]] = {}
    for payment in payments:
        day = payment.paid_at.astimezone(timezone.utc).date()
        grouped.setdefault(day, []).append(payment)
    return grouped


def _exact_extra_copies(payments: list[Payment]) -> int:
    if len({p.payment_id for p in payments}) == len(payments):
        return 0
    counts: dict[tuple[str, str, str, str, str], int] = {}
    for payment in payments:
        key = payment.identity()
        counts[key] = counts.get(key, 0) + 1
    return sum(count - 1 for count in counts.values() if count > 1)


def _conflict_ids(payments: list[Payment]) -> set[str]:
    first = {}
    conflicts = set()
    for p in payments:
        previous = first.setdefault(p.payment_id, p)
        if previous is not p and previous.identity() != p.identity():
            conflicts.add(p.payment_id)
    return conflicts


def _similar_group_count(payments: list[Payment]) -> int:
    groups: dict[tuple[str, str, date], set[str]] = {}
    for payment in _one_copy(payments):
        if payment.status != "success":
            continue
        day = payment.paid_at.astimezone(timezone.utc).date()
        key = (payment.subscription_id, format(payment.amount, "f"), day)
        groups.setdefault(key, set()).add(payment.payment_id)
    return sum(1 for ids in groups.values() if len(ids) > 1)


def _bad_amount_count(payments: list[Payment]) -> int:
    return sum(1 for payment in payments if not payment.amount.is_finite() or payment.amount <= 0 or payment.amount * 100 != (payment.amount * 100).to_integral_value())


def _bad_status_count(payments: list[Payment]) -> int:
    return sum(1 for payment in payments if payment.status not in KNOWN_STATUSES)


def _one_copy(payments: list[Payment]) -> list[Payment]:
    if len({p.payment_id for p in payments}) == len(payments):
        return payments
    seen: set[tuple[str, str, str, str, str]] = set()
    kept = []
    for payment in payments:
        key = payment.identity()
        if key in seen:
            continue
        seen.add(key)
        kept.append(payment)
    return kept


def _day_revenue(
    day: date,
    payments: list[Payment],
    conflict_ids: set[str],
    missing: list[date],
    incomplete: dict[date, str],
) -> Decimal | None:
    if day in missing or day in incomplete:
        return None
    total = Decimal("0.00")
    for payment in _one_copy(payments):
        if payment.payment_id in conflict_ids:
            continue
        if not payment.amount.is_finite() or payment.amount <= 0 or payment.status not in KNOWN_STATUSES:
            continue
        if payment.status != "success":
            continue
        total += payment.amount
    return total.quantize(Decimal("0.01"))


def _incomplete_reason(payments: list[Payment], reference: list[DayStat]) -> str | None:
    stat = _stat_from_payments(payments)
    reasons = []
    held = []
    count_usual = _usual([item.payments for item in reference])
    if count_usual is not None and stat.payments <= VOLUME_RATIO * count_usual:
        reasons.append(
            f"платежей {stat.payments}, это не больше половины медианы {count_usual:.0f}"
        )
    elif count_usual is not None:
        held.append(f"платежей {stat.payments} при медиане {count_usual:.0f}")
    hour_usual = _usual([item.hours for item in reference])
    if hour_usual is not None and stat.hours <= VOLUME_RATIO * hour_usual:
        reasons.append(f"часов с платежами {stat.hours}, медиана {hour_usual:.0f}")
    elif hour_usual is not None:
        held.append(f"часов {stat.hours} при медиане {hour_usual:.0f}")
    span_usual = _usual([item.span for item in reference if item.span is not None])
    if (
        span_usual is not None
        and stat.span is not None
        and stat.span <= VOLUME_RATIO * span_usual
    ):
        reasons.append(
            f"платежи с {stat.min_hour}:00 по {stat.max_hour}:00 UTC, "
            f"размах {stat.span} ч при медиане {span_usual:.0f}"
        )
    elif span_usual is not None and stat.span is not None:
        held.append(
            f"размах {stat.min_hour}:00–{stat.max_hour}:00 UTC "
            f"({stat.span} ч при медиане {span_usual:.0f})"
        )
    if not reasons:
        return None
    if held:
        reasons.append("порог не нарушен: " + ", ".join(held))
    return "; ".join(reasons)


def _stat_from_payments(payments: list[Payment]) -> DayStat:
    hours = {payment.paid_at.astimezone(timezone.utc).hour for payment in payments}
    day = payments[0].paid_at.astimezone(timezone.utc).date()
    return DayStat(
        day=day,
        payments=len(payments),
        hours=len(hours),
        min_hour=min(hours),
        max_hour=max(hours),
    )


def _usual(values: list[int]) -> float | None:
    if not values:
        return None
    return float(median(values))


def _exact_check(extra_copies: int) -> Check:
    passed = extra_copies == 0
    return Check(
        code="exact_duplicates",
        passed=passed,
        checks="Точные копии одного платежа не должны увеличивать выручку.",
        on_error="Считать такой платёж один раз и не суммировать копии.",
        detail=(
            "Лишних копий нет."
            if passed
            else f"Лишних копий {extra_copies}: в выручке каждая учтена один раз."
        ),
    )


def _conflict_check(conflict_ids: int) -> Check:
    passed = conflict_ids == 0
    return Check(
        code="conflicting_records",
        passed=passed,
        checks=(
            "Один payment_id с разными суммой, статусом, временем или подпиской "
            "нельзя молча склеить."
        ),
        on_error=(
            "Не выбирать одну из версий. Исключить id из выручки и отдать на проверку."
        ),
        detail="Конфликтов нет." if passed else f"Конфликтующих id: {conflict_ids}.",
    )


def _similar_check(groups: int) -> Check:
    passed = groups == 0
    return Check(
        code="similar_charges",
        passed=passed,
        checks=(
            "Два успешных списания одной подписки на одну сумму в одни сутки UTC "
            "похожи на повтор, а не на обычный месячный платёж."
        ),
        on_error="Не склеивать строки. Оставить обе и отметить группу на проверку.",
        detail="Похожих групп нет." if passed else f"Групп на проверку: {groups}.",
    )


def _calendar_check(days: list[date], missing: list[date], valid_sessions: int) -> Check:
    passed = not missing
    if passed:
        detail = f"Все {len(days)} суток календаря есть в платежах."
    else:
        listed = ", ".join(day.isoformat() for day in missing)
        detail = (
            f"В календаре нет платежей за {listed}. "
            f"Корректных сессий за период: {valid_sessions}. "
            "groupby по имеющимся строкам этот пропуск не показывает."
        )
    return Check(
        code="calendar_gap",
        passed=passed,
        checks="Каждый день запрошенного периода есть среди платежей, а не только среди групп.",
        on_error="Не подставлять выручку 0. Считать день пропущенным, выручка недоступна.",
        detail=detail,
    )


def _completeness_check(
    incomplete: dict[date, str],
    reference: list[DayStat],
    present_days: int,
) -> Check:
    described = (
        "Полнота дня по числу платежей, по числу часов с платежами и по размаху часов. "
        "Порог — половина медианы предыдущих 28 суток, не фиксированное число строк."
    )
    action = "Пометить день неполным и не отдавать выручку как обычное снижение."
    if not reference:
        return Check(
            code="day_completeness",
            passed=False,
            checks=described,
            on_error=action,
            detail="Нет предыдущих 28 суток для сравнения, полноту оценить нельзя.",
        )
    if present_days == 0:
        return Check(
            code="day_completeness",
            passed=True,
            checks=described,
            on_error=action,
            detail="В периоде нет суток с платежами, сравнивать объём не с чем.",
        )
    passed = not incomplete
    if passed:
        detail = (
            f"Дни не ниже половины медианы по {len(reference)} предыдущим суткам "
            "с платежами."
        )
    else:
        parts = [f"{day.isoformat()}: {reason}" for day, reason in incomplete.items()]
        detail = " ".join(parts)
    return Check(
        code="day_completeness",
        passed=passed,
        checks=described,
        on_error=action,
        detail=detail,
    )


def _unique_check(extra_copies: int, conflict_ids: int) -> Check:
    repeated = extra_copies + conflict_ids
    passed = repeated == 0
    if passed:
        detail = "Каждый payment_id встречается один раз."
    else:
        detail = (
            f"Повторов id: лишних точных копий {extra_copies}, "
            f"конфликтующих id {conflict_ids}."
        )
    return Check(
        code="payment_id_unique",
        passed=passed,
        checks="payment_id уникален: одна строка источника — один платёж.",
        on_error="Не строить выручку на повторяющемся id, пока копии не разобраны.",
        detail=detail,
    )


def _amount_status_check(bad_amount: int, bad_status: int) -> Check:
    passed = bad_amount == 0 and bad_status == 0
    return Check(
        code="amount_and_status",
        passed=passed,
        checks="Сумма платежа больше нуля, статус только success, failed или refunded.",
        on_error="Не включать такие строки ни в выручку, ни в долю неуспешных.",
        detail=(
            "Суммы и статусы в известном наборе."
            if passed
            else f"Сумма не больше нуля: {bad_amount}. Неизвестный статус: {bad_status}."
        ),
    )


def _session_check(invalid_sessions: int) -> Check:
    passed = invalid_sessions == 0
    return Check(
        code="session_order",
        passed=passed,
        checks="Сессия не заканчивается раньше, чем начинается.",
        on_error="Не учитывать такие сессии в использовании. В загрузку они уже не попадают.",
        detail=(
            "Таких сессий нет."
            if passed
            else f"Сессий с концом раньше начала: {invalid_sessions}."
        ),
    )


def _revenue_match_check(
    source_revenue: Decimal,
    joined_revenue: Decimal,
    revenue_by_day: dict[date, Decimal | None],
) -> Check:
    source = _money(source_revenue)
    joined = _money(joined_revenue)
    passed = source.is_finite() and joined.is_finite() and source == joined
    published = ", ".join(
        f"{day.isoformat()}={'недоступна' if value is None else value}"
        for day, value in revenue_by_day.items()
    )
    if passed:
        detail = (
            f"Сумма успешных платежей в источнике {source} равна сумме после соединения "
            f"с подписками. Опубликовано: {published}."
        )
    else:
        detail = (
            f"Источник {source}, после соединения с подписками {joined}. "
            "Строки потерялись или размножились."
        )
    return Check(
        code="revenue_matches_source",
        passed=passed,
        checks=(
            "Выручка после соединения платежей с подписками равна сумме успешных "
            "платежей в источнике. Соединение с участниками подписки сюда не входит."
        ),
        on_error="Не публиковать выручку, пока соединение не перестанет терять или дублировать строки.",
        detail=detail,
    )


def _unavailable_check(
    revenue_by_day: dict[date, Decimal | None],
    missing: list[date],
    incomplete: dict[date, str],
) -> Check:
    bad_days = set(missing) | set(incomplete)
    leaked = [
        day.isoformat()
        for day in bad_days
        if revenue_by_day.get(day) is not None
    ]
    passed = not leaked
    if not bad_days:
        detail = "Пропущенных и неполных дней нет, правило подставлять ноль не сработало."
    elif passed:
        listed = ", ".join(sorted(day.isoformat() for day in bad_days))
        detail = f"За {listed} выручка недоступна, не ноль."
    else:
        detail = "Выручка подставлена числом за " + ", ".join(leaked) + "."
    return Check(
        code="revenue_unavailable",
        passed=passed,
        checks="Если платёжный день пропущен или неполон, выручка за него недоступна, а не ноль.",
        on_error="Не отправлять сообщение, что выручка упала до нуля. Пометить день как нет данных.",
        detail=detail,
    )


def _money(value: object) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _parse_day(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("день задаётся как YYYY-MM-DD") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Проверить качество платежей и сессий ПРАЙМ за период UTC."
    )
    parser.add_argument("--start", required=True, type=_parse_day)
    parser.add_argument("--end", type=_parse_day)
    args = parser.parse_args(argv)
    end = args.end if args.end is not None else args.start + timedelta(days=1)
    report = check_period(args.start, end)
    for item in report.checks:
        state = "ok" if item.passed else "fail"
        print(f"[{state}] {item.code}")
        print(f"проверяет: {item.checks}")
        print(f"при ошибке: {item.on_error}")
        print(f"итог: {item.detail}")
    return 0 if all(item.passed for item in report.checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
