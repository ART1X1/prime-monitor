from datetime import date, timedelta


def get_report_periods(report_date, period):
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)

    if period == "day":
        current_end = report_date - timedelta(days=1)
        current_start = current_end
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end

    elif period == "week":
        current_end = report_date - timedelta(days=report_date.weekday() + 1)
        current_start = current_end - timedelta(days=6)
        previous_end = current_start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=6)

    else:
        raise ValueError("Unknown report period")

    return current_start, current_end, previous_start, previous_end
