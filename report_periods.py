from datetime import date, timedelta


def get_day_periods(report_date: date) -> dict:
    current_day = report_date - timedelta(days=1)
    previous_day = current_day - timedelta(days=1)

    return {
        "report_date": report_date,
        "current_start": current_day,
        "current_end": current_day,
        "previous_start": previous_day,
        "previous_end": previous_day,
    }


def get_week_periods(report_date: date) -> dict:
    current_end = report_date - timedelta(days=1)
    current_start = current_end - timedelta(days=6)

    previous_end = current_start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=6)

    return {
        "report_date": report_date,
        "current_start": current_start,
        "current_end": current_end,
        "previous_start": previous_start,
        "previous_end": previous_end,
    }


def get_report_periods(report_date: date, period: str) -> dict:
    if period == "day":
        return get_day_periods(report_date)

    if period == "week":
        return get_week_periods(report_date)

    raise ValueError("period должен быть 'day' или 'week'")
