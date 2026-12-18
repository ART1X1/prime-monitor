"""Объединение бизнес-метрик по подтверждённым дневным агрегатам."""

from datetime import date, timedelta
from decimal import Decimal, localcontext
from math import isclose, isfinite

from .factor_analysis import calculate_factor_analysis
from .inflation_analysis import compare_with_inflation
from .metrics import average_active_base, revenue_for_period
from .payment_metrics import average_payment, decline_rate, refund_rate, payments_per_subscription
from .report_periods import get_report_periods


def _valid_count(value):
    return type(value) is int and value >= 0


def _payments_ok(day):
    if day.get("payments_ok") is not True:
        return False
    a, n, r = (day.get(key) for key in ("attempts", "successful", "revenue_minor"))
    if "failed" in day or "refunded" in day:
        failed, refunded = day.get("failed"), day.get("refunded")
        if not all(_valid_count(value) for value in (a, n, failed, refunded)) or a != n + failed + refunded:
            return False
    return (
        all(_valid_count(value) for value in (a, n, r))
        and a > 0 and n <= a and (n == 0) == (r == 0)
    )


def _subscriptions_ok(day):
    return day.get("subscriptions_ok") is True and _valid_count(day.get("active_end"))


def _index_days(days, report_date):
    if not isinstance(days, list):
        raise ValueError("days должен быть списком дневных агрегатов")
    index = {}
    for row in days:
        if not isinstance(row, dict):
            raise ValueError("Дневной агрегат должен быть словарём")
        day = date.fromisoformat(str(row["date"]))
        if day >= report_date:
            continue
        if day in index:
            # Недостоверны обе записи; не выбираем произвольно одну из них.
            index[day] = None
        else:
            index[day] = row
    return index


def _calculate_period(index, start, end, usage_loader=None, churn_loader=None):
    expected = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    records = [index.get(day) for day in expected]
    missing = [day.isoformat() for day, row in zip(expected, records) if row is None]
    payment_errors = [
        day.isoformat() for day, row in zip(expected, records)
        if row is not None and not _payments_ok(row)
    ]
    subscription_errors = [
        day.isoformat() for day, row in zip(expected, records)
        if row is not None and not _subscriptions_ok(row)
    ]
    payments_ok = not missing and not payment_errors
    subscriptions_ok = not missing and not subscription_errors
    metrics = {
        "revenue": revenue_for_period(records) if payments_ok else None,
        "average_active": average_active_base(records) if subscriptions_ok else None,
        "payment_frequency": payments_per_subscription(records) if payments_ok and subscriptions_ok else None,
        "average_payment": average_payment(records) if payments_ok else None,
        "decline_rate": decline_rate(records) if payments_ok else None,
        "refund_rate": refund_rate(records) if payments_ok else None,
        "churn_rate": None,
        "sessions_per_100": None,
    }
    usage_reason = "Не подключён загрузчик корректных сессий."
    if usage_loader is not None:
        if not subscriptions_ok or any(not _valid_count(row.get("sessions")) or row["sessions"] == 0 for row in records):
            usage_reason = "Нет подтверждённых остатков базы или сессий за все дни."
        else:
            usage = usage_loader(records)
            metrics["sessions_per_100"] = usage["sessions_per_100"]
            usage_reason = None if metrics["sessions_per_100"] is not None else "Нет корректных сессий за все дни или активная база равна нулю."
    churn_reason = "Не подключён загрузчик оттока."
    churn_details = None
    if churn_loader is not None:
        if not subscriptions_ok:
            churn_reason = "Не подтверждена полнота данных о подписках за период."
        else:
            # load_churn ожидает полуоткрытый интервал UTC [start, end).
            churn = churn_loader(start, end + timedelta(days=1))
            active = churn.get("active_start")
            churned = churn.get("churned")
            rate = churn.get("churn_rate")
            if not (_valid_count(active) and _valid_count(churned) and churned <= active):
                churn_reason = "Некорректные данные начальной когорты."
            elif active == 0:
                churn_details = {"active_start": 0, "churned": 0}
                churn_reason = "Нет активных подписок на начало периода."
            elif (type(rate) in (int, float) and isfinite(rate)
                  and 0 <= rate <= 1 and isclose(rate, churned / active, rel_tol=1e-9)):
                churn_details = {"active_start": active, "churned": churned}
                metrics["churn_rate"] = rate
                churn_reason = None
            else:
                churn_reason = "Доля оттока не соответствует данным начальной когорты."
    return {
        "usage_reason": usage_reason,
        "churn_reason": churn_reason,
        "churn_details": churn_details,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "metrics": metrics,
        "quality": {
            "payments_ok": payments_ok,
            "subscriptions_ok": subscriptions_ok,
            "missing_or_duplicate_dates": missing,
            "invalid_payment_dates": payment_errors,
            "invalid_subscription_dates": subscription_errors,
        },
    }, records


def _factor_inputs(period, records):
    complete = period["quality"]["payments_ok"] and period["quality"]["subscriptions_ok"]
    aggregate = {
        "period_start": period["period_start"],
        "period_end": period["period_end"],
        "data_complete": complete,
    }
    if complete:
        with localcontext() as ctx:
            ctx.prec = 40
            aggregate.update(
                average_active=str(Decimal(sum(row["active_end"] for row in records)) / len(records)),
                successful_payments=sum(row["successful"] for row in records),
                revenue=str(Decimal(sum(row["revenue_minor"] for row in records)) / 100),
            )
    return aggregate


def build_business_report(report_date, days, inflation_rows=None, *, usage_loader=None, churn_loader=None):
    """Дневные и недельные сравнения; входные даты относятся к суткам UTC.

    Флаги payments_ok и subscriptions_ok должны быть подтверждены загрузчиком.
    Здесь они дополнительно проверяются вместе со структурой агрегатов.
    usage_loader и churn_loader — функции load_service_usage и load_churn
    из модулей коллег. По умолчанию они не вызываются: офлайн-режим
    не должен обращаться к PostgreSQL.
    """
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    index = _index_days(days, report_date)
    result = {"report_date": report_date.isoformat(), "comparisons": {}}
    for period in ("day", "week"):
        c_start, c_end, p_start, p_end = get_report_periods(report_date, period)
        current, current_rows = _calculate_period(index, c_start, c_end, usage_loader, churn_loader)
        previous, previous_rows = _calculate_period(index, p_start, p_end, usage_loader, churn_loader)
        result["comparisons"][period] = {"previous": previous, "current": current}
        if period == "week":
            result["factor_analysis"] = calculate_factor_analysis(
                report_date, _factor_inputs(previous, previous_rows),
                _factor_inputs(current, current_rows),
            )

    # Месячное сравнение тоже не должно использовать непроверенные дни.
    inflation_days = [
        {**row, "date": day.isoformat(), "payments_ok": True}
        for day, row in index.items() if row is not None and _payments_ok(row)
    ]
    result["inflation"] = compare_with_inflation(
        inflation_days, inflation_rows, report_date
    )
    result["unavailable_metrics"] = {}
    if churn_loader is None:
        result["unavailable_metrics"]["churn_rate"] = "Модуль churn.py есть; нужен подключённый источник подписок и проверка полноты."
    if usage_loader is None:
        result["unavailable_metrics"]["sessions_per_100"] = "Модуль service_usage.py есть; нужен load_daily и подключение проверки сессий к PostgreSQL."
    return result
