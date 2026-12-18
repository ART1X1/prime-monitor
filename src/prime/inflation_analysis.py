"""Сравнение среднего платежа ПРАЙМ с годовой инфляцией.

days — список дневных данных из load_daily за оба полных месяца.
Пометка payments_ok=False исключает месяц с неполной выгрузкой.
inflation_rows — список словарей. Например, для июля 2026 года
{"month": "2026-07", "inflation_pct": 5.98, "published_at": "2026-08-12"}.
Проценты берём из столбца «Инфляция, % г/г» https://www.cbr.ru/hd_base/infl/
Дату публикации берём из выпуска Росстата, без неё строку пропускаем.
"""

from calendar import monthrange
from datetime import date
from math import isfinite

from .payment_metrics import average_payment


def _coerce_rows(inflation_rows):
    """Принять словарь, список или результат inflation.load_inflation."""
    if inflation_rows is None:
        return []
    if hasattr(inflation_rows, "as_rows"):
        return inflation_rows.as_rows()
    if isinstance(inflation_rows, dict):
        return [inflation_rows]
    if hasattr(inflation_rows, "published_on"):
        return [_release_dict(inflation_rows)]
    rows = []
    for item in inflation_rows:
        if isinstance(item, dict):
            rows.append(item)
        elif hasattr(item, "published_on"):
            rows.append(_release_dict(item))
    return rows


def _release_dict(release):
    month = release.month
    published = release.published_on
    percent = getattr(release, "yoy_percent")
    return {
        "month": month.strftime("%Y-%m"),
        "inflation_pct": format(percent, "f"),
        "published_at": published.isoformat(),
    }


def latest_inflation(inflation_rows, report_date):
    """Для утреннего отчёта брать только публикации до дня отчёта."""
    latest = None
    inflation_rows = _coerce_rows(inflation_rows)
    for row in inflation_rows:
        try:
            month = date.fromisoformat(str(row["month"])[:7] + "-01")
            published = date.fromisoformat(str(row["published_at"])[:10])
            rate = float(str(row["inflation_pct"]).replace(",", "."))
        except (KeyError, TypeError, ValueError):
            continue

        if not isfinite(rate) or rate <= -100:
            continue
        if month.year < 2 or published >= report_date:
            continue
        if month >= published.replace(day=1):
            continue
        if latest is None or (month, published) > latest[:2]:
            latest = (month, published, rate)
    return latest


def monthly_average(days, month):
    """За месяц нужны все календарные дни без повторов и пропусков."""
    rows = []
    seen = set()
    for day in days or []:
        try:
            day_date = date.fromisoformat(str(day.get("date")))
        except ValueError:
            continue
        if day_date.replace(day=1) != month:
            continue
        if day_date in seen or day.get("payments_ok") is False:
            return None
        if day.get("revenue_minor") is None or day.get("successful") is None:
            return None
        seen.add(day_date)
        rows.append(day)

    if len(rows) != monthrange(month.year, month.month)[1]:
        return None
    payment = average_payment(rows)
    if payment is None or not isfinite(payment) or payment <= 0:
        return None
    return payment


def format_number(value):
    return f"{value:.2f}".replace(".", ",").replace("-0,00", "0,00")


def compare_with_inflation(days, inflation_rows, report_date):
    """Вернуть показатели и готовый текст для исторического отчёта."""
    report_date = date.fromisoformat(str(report_date)[:10])
    result = {
        "status": "unavailable",
        "month": None,
        "published_at": None,
        "inflation_pct": None,
        "average_payment": None,
        "previous_average_payment": None,
        "payment_growth_pct": None,
        "difference_pp": None,
        "real_growth_pct": None,
        "message": "На дату отчёта нет доступных данных об инфляции.",
    }

    release = latest_inflation(inflation_rows, report_date)
    if release is None:
        return result

    month, published, inflation = release
    previous_month = month.replace(year=month.year - 1)
    current = monthly_average(days, month)
    previous = monthly_average(days, previous_month)
    result["month"] = month.strftime("%Y-%m")
    result["published_at"] = published.isoformat()
    result["inflation_pct"] = inflation
    result["average_payment"] = current
    result["previous_average_payment"] = previous

    info = f"Годовая инфляция за {month:%m.%Y} составила {format_number(inflation)} %."
    if previous is None or current is None:
        result["status"] = "reference"
        result["message"] = (
            f"{info} Для сравнения нужны полные данные об успешных платежах "
            f"за {previous_month:%m.%Y} и {month:%m.%Y}."
        )
        return result

    growth = (current / previous - 1) * 100
    difference = round(growth - inflation, 2)
    real_growth = (current / previous / (1 + inflation / 100) - 1) * 100

    result["status"] = "ok"
    result["payment_growth_pct"] = round(growth, 2)
    result["difference_pp"] = difference
    result["real_growth_pct"] = round(real_growth, 2)
    if difference > 0:
        conclusion = f"Темп изменения платежа выше инфляции на {format_number(difference)} п. п."
    elif difference < 0:
        conclusion = f"Темп изменения платежа ниже инфляции на {format_number(abs(difference))} п. п."
    else:
        conclusion = "Изменение платежа совпало с инфляцией."
    result["message"] = (
        f"Средний платёж за {previous_month:%m.%Y} — {format_number(previous)} ₽, "
        f"за {month:%m.%Y} — {format_number(current)} ₽. "
        f"Изменение за год — {format_number(growth)} %. {info} {conclusion} "
        f"С учётом инфляции изменение составило {format_number(real_growth)} %."
    )
    return result
