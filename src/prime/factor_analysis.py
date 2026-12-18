"""Факторный анализ выручки за две последовательные недели."""

from datetime import date

from .report_periods import get_report_periods
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext


MONEY = Decimal("0.01")


def get_factor_periods(report_date):
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    current_start, current_end, previous_start, previous_end = get_report_periods(report_date, "week")
    return {
        "report_date": report_date.isoformat(),
        "previous_start": previous_start.isoformat(),
        "previous_end": previous_end.isoformat(),
        "current_start": current_start.isoformat(),
        "current_end": current_end.isoformat(),
    }


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Отсутствующее или некорректное числовое значение") from None
    if not number.is_finite() or number < 0:
        raise ValueError("Показатели должны быть конечными и неотрицательными")
    return number


def _money(value):
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def _read_metrics(metrics, start, end):
    if not isinstance(metrics, dict) or metrics.get("data_complete") is not True:
        raise ValueError("Нет подтверждения полноты и качества данных за неделю")
    if str(metrics.get("period_start")) != start or str(metrics.get("period_end")) != end:
        raise ValueError("Границы переданных данных не соответствуют отчётному периоду")

    active = _decimal(metrics.get("average_active"))
    payments = _decimal(metrics.get("successful_payments"))
    revenue = _money(_decimal(metrics.get("revenue")))
    if payments != payments.to_integral_value():
        raise ValueError("Количество успешных платежей должно быть целым")
    if active == 0:
        raise ValueError("Средняя активная база равна нулю: частота платежей не определена")
    if payments == 0:
        raise ValueError("Нет успешных платежей: средний платёж не определён")
    if revenue == 0:
        raise ValueError("Нулевая выручка при наличии успешных платежей")
    return active, payments, revenue


def _describe(active, payments, revenue):
    return {
        "average_active": str(active),
        "successful_payments": int(payments),
        "revenue": str(revenue),
        "payment_frequency": str((payments / active).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
        "average_payment": str((revenue / payments).quantize(MONEY, rounding=ROUND_HALF_UP)),
    }


def calculate_factor_analysis(report_date, previous, current):
    """Декомпозиция R = A × (N/A) × (R/N) методом цепных подстановок.

    Вход: агрегаты за каждую из двух недель; data_complete=True означает,
    что соответствующие проверки качества и полноты пройдены.
    Выход: денежные значения в рублях в строковом формате с точностью до копейки.
    """
    periods = get_factor_periods(report_date)
    result = {**periods, "status": "unavailable", "reason": None}
    with localcontext() as ctx:
        ctx.prec = 40
        try:
            a0, n0, r0 = _read_metrics(previous, periods["previous_start"], periods["previous_end"])
        except (ValueError, InvalidOperation) as exc:
            result["reason"] = f"Предыдущий период: {exc}"
            return result
        try:
            a1, n1, r1 = _read_metrics(current, periods["current_start"], periods["current_end"])
        except (ValueError, InvalidOperation) as exc:
            result["reason"] = f"Текущий период: {exc}"
            return result

        # R0 = A0 × F0 × P0, F=N/A, P=R/N.
        # После замены A: A1 × F0 × P0 = (A1/A0) × R0.
        # После замены F: A1 × F1 × P0 = N1 × (R0/N0).
        # После замены P: A1 × F1 × P1 = R1.
        level_after_base = _money(a1 * r0 / a0)
        level_after_frequency = _money(n1 * r0 / n0)
        base_effect = level_after_base - r0
        frequency_effect = level_after_frequency - level_after_base
        price_effect = r1 - level_after_frequency
        total_change = r1 - r0

        result.update(
            status="ok",
            previous=_describe(a0, n0, r0),
            current=_describe(a1, n1, r1),
            previous_revenue=str(r0),
            current_revenue=str(r1),
            base_effect=str(base_effect),
            frequency_effect=str(frequency_effect),
            price_effect=str(price_effect),
            total_change=str(total_change),
        )
    return result
