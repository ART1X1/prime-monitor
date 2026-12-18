"""Дневные агрегаты UTC. Проверки платежей выполняются до агрегации."""

import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from .business_report import build_business_report
from .checks import Check, check_daily_periods
from .config import get_engine
from .inflation import load_inflation, enough_payment_history, InflationError
from .inflation_analysis import latest_inflation
from .load import SET_UTC_SQL, SUBSCRIPTIONS_SQL, period_bounds, _public_db_error
from .service_usage import load_service_usage
from .churn import churn_rate

REQUIRED_PAYMENT_CHECKS = {
    "calendar_gap", "day_completeness", "payment_id_unique", "exact_duplicates",
    "conflicting_records", "amount_and_status", "revenue_matches_source",
}


def payment_counts(payments):
    """Считаем все итоговые статусы; неверные строки не считаем валидными."""
    def decimal(amount):
        try:
            return Decimal(str(amount))
        except InvalidOperation:
            return Decimal("NaN")
    successful = [decimal(amount) for amount, status in payments if status == "success"]
    counts = dict(attempts=len(payments), successful=len(successful),
                  failed=sum(status == "failed" for _, status in payments),
                  refunded=sum(status == "refunded" for _, status in payments))
    amounts = [decimal(amount) for amount, _ in payments]
    valid = all(amount.is_finite() and amount > 0 and amount * 100 == (amount * 100).to_integral_value()
                for amount in amounts)
    valid = valid and counts["attempts"] == counts["successful"] + counts["failed"] + counts["refunded"]
    revenue = sum(successful, Decimal(0)) * 100 if valid else None
    return {**counts, "revenue_minor": int(revenue) if revenue is not None else None}, valid


def read_daily(path, start, end, *, confirmed=False):
    """Совместимый адаптер предварительно проверенной локальной выгрузки."""
    rows = []
    with closing(sqlite3.connect(path)) as conn:
        day = start
        while day < end:
            next_day = day + timedelta(days=1)
            lo, hi = (d.isoformat() + "T00:00:00.000000+00:00" for d in (day, next_day))
            payments = conn.execute("select amount, status from payments where paid_at >= ? and paid_at < ?", (lo, hi)).fetchall()
            counts, valid = payment_counts(payments)
            active = conn.execute("select count(*) from subscriptions where started_at < ? and (ended_at is null or ended_at >= ?)", (hi, hi)).fetchone()[0]
            sessions = conn.execute("select valid_sessions from sessions where day = ?", (day.isoformat(),)).fetchone()
            rows.append(dict(date=day.isoformat(), **counts, active_end=active,
                             sessions=sessions[0] if sessions else None,
                             payments_ok=confirmed and valid and bool(payments),
                             subscriptions_ok=confirmed))
            day = next_day
    return rows


def load_windows(report_date, month=None):
    report_date = date.fromisoformat(str(report_date))
    recent = (report_date - timedelta(days=14), report_date)
    if month is None:
        return (recent,)
    def bounds(m):
        return m, (m.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (recent, bounds(month.replace(year=month.year-1)), bounds(month))


def _missing_windows(start, end, existing):
    """Не загружать заново дни из двух недель или уже полученного месяца."""
    current = start
    while current < end:
        if current in existing:
            current += timedelta(days=1)
            continue
        left = current
        while current < end and current not in existing:
            current += timedelta(days=1)
        yield left, current


def _midnight(day):
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _subscription_rows(engine, start, end):
    lo, hi = period_bounds(start, end)
    with engine.connect() as conn:
        conn.execute(SET_UTC_SQL)
        rows = conn.execute(SUBSCRIPTIONS_SQL, {"period_start": lo, "period_end": hi}).mappings()
        def utc(value):
            if value is None:
                return None
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return [{**row, "started_at": utc(row["started_at"]), "ended_at": utc(row["ended_at"])} for row in rows]


def _active_rows(subscriptions, day):
    point = _midnight(day)
    return [s for s in subscriptions if s["started_at"] < point
            and (s["ended_at"] is None or s["ended_at"] >= point)]


def _valid_subscriptions(rows):
    return (all(s["subscription_id"] is not None and
                (s["ended_at"] is None or s["ended_at"] >= s["started_at"]) for s in rows)
            and len({s["subscription_id"] for s in rows}) == len(rows))


def _make_rows(checked, subscriptions=None):
    rows, checks = {}, []
    for day, data in checked.items():
        quality = list(data.report.checks)
        passed = {c.code for c in quality if c.passed}
        counts, valid = payment_counts([(p.amount, p.status) for p in data.payments])
        payment_ok = (valid and REQUIRED_PAYMENT_CHECKS <= passed
                      and not any(c.code in {"cross_day_conflicts", "payment_id_present"} and not c.passed for c in quality)
                      and data.report.revenue_by_day.get(day) is not None)
        row = dict(date=day.isoformat(), **counts, payments_ok=payment_ok)
        if subscriptions is not None:
            active = _active_rows(subscriptions, day + timedelta(days=1))
            start_active = _active_rows(subscriptions, day)
            # Пустая база не подтверждает полноту выгрузки.
            subscriptions_ok = bool(active or start_active) and _valid_subscriptions(active) and _valid_subscriptions(start_active)
            row.update(active_end=len(active), subscriptions_ok=subscriptions_ok, sessions=data.sessions)
            quality.append(Check("subscriptions_complete", subscriptions_ok,
                "Наличие и уникальность остатков подписок", "Не считать зависимые от подписок метрики.",
                "Остатки подписок доступны." if subscriptions_ok else "Нет подтверждённых остатков или обнаружены дубли подписок."))
            quality.append(Check("sessions_present", bool(data.sessions),
                "Наличие корректных сессий", "Не считать использование сервисов.",
                f"Корректных сессий: {data.sessions or 0}."))
        rows[day] = row
        checks.extend(dict(asdict(c), date=day.isoformat()) for c in quality)
    return rows, checks


def load_live_report(report_date, *, confirmed=False, inflation_rows=None):
    """Автоматическая проверка качества; --confirmed не отменяет проверки."""
    report_date = date.fromisoformat(str(report_date))
    inflation_note = None
    engine = get_engine()
    if inflation_rows is None:
        try:
            inflation_rows = load_inflation(report_date)
            inflation_note = inflation_rows.note
        except (InflationError, OSError):
            inflation_rows = []
            inflation_note = "Источник инфляции недоступен."
    release = latest_inflation(inflation_rows, report_date)
    month = release[0] if release and enough_payment_history(release[0]) else None
    windows = load_windows(report_date, month)
    try:
        start, end = windows[0]
        checked = check_daily_periods(start, end, engine=engine)
        subscriptions = _subscription_rows(engine, start, end)
        rows, checks = _make_rows(checked, subscriptions)

        # Инфляционная история не может перезаписать качество двух недель.
        for start, end in windows[1:]:
            for lo, hi in _missing_windows(start, end, rows):
                try:
                    extra = check_daily_periods(lo, hi, engine=engine, payments_only=True)
                    extra_rows, _ = _make_rows(extra)
                    rows.update(extra_rows)
                except Exception as exc:
                    # История для инфляции справочная; технический сбой основного окна
                    # по-прежнему прерывает запуск, а этот оставляет основной отчёт.
                    inflation_note = "Не удалось получить дополнительную историю платежей для инфляции."

        def usage(records):
            return load_service_usage(records, engine=engine)

        def churn(start, end):
            cohort = _active_rows(subscriptions, start)
            if not _valid_subscriptions(cohort):
                return {"active_start": None, "churned": None, "churn_rate": None}
            count = len(cohort)
            ended = sum(s["ended_at"] is not None and s["ended_at"] < _midnight(end) for s in cohort)
            return {"active_start": count, "churned": ended, "churn_rate": churn_rate(count, ended)}

        result = build_business_report(report_date, list(rows.values()), inflation_rows,
                                       usage_loader=usage, churn_loader=churn)
    except Exception as exc:
        raise _public_db_error(exc) from None
    finally:
        engine.dispose()
    result["quality_checks"] = checks
    if inflation_note and release is None:
        result["inflation"]["message"] = inflation_note
    elif inflation_note and inflation_note.startswith("Не удалось"):
        result["inflation"]["message"] += " " + inflation_note
    result["source"] = result["factor_analysis"]["source"] = "live_postgresql"
    return result
