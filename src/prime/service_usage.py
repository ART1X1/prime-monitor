"""Использование сервисов ПРАЙМ за день или неделю."""

from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import text

from .config import get_engine


USAGE_SQL = """
SELECT count(DISTINCT usage_id) AS valid_sessions,
       count(DISTINCT date(started_at)) AS days_with_sessions
FROM prime.service_usage
WHERE started_at >= :start_at AND started_at < :end_at
  AND ended_at > started_at
  AND usage_id IS NOT NULL
"""


def sessions_per_100(valid_sessions, subscription_days):
    """Число корректных сессий на 100 активных подписок в сутки."""
    if valid_sessions is None or subscription_days is None:
        return None
    if valid_sessions < 0 or subscription_days <= 0:
        return None
    return valid_sessions * 100 / subscription_days


def load_service_usage(days, *, engine=None):
    """Принять данные load_daily за один день или неделю и посчитать метрику."""
    result = {"valid_sessions": None, "subscription_days": None, "sessions_per_100": None}
    if not days or len(days) not in (1, 7):
        return result

    try:
        start = date.fromisoformat(days[0]["date"])
    except (KeyError, TypeError, ValueError):
        return result

    subscription_days = 0
    for offset, day in enumerate(days):
        expected_date = start + timedelta(days=offset)
        if day.get("date") != expected_date.isoformat():
            return result
        active = day.get("active_end")
        if active is None or active < 0 or day.get("sessions") is None:
            return result
        subscription_days += active

    result["subscription_days"] = subscription_days
    end = start + timedelta(days=len(days))
    bounds = {
        "start_at": datetime.combine(start, time.min, tzinfo=timezone.utc),
        "end_at": datetime.combine(end, time.min, tzinfo=timezone.utc),
    }

    close_engine = engine is None
    if close_engine:
        engine = get_engine()

    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '60s'")
            row = connection.execute(text(USAGE_SQL), bounds).mappings().one()
    finally:
        if close_engine:
            engine.dispose()

    if row["days_with_sessions"] == len(days):
        result["valid_sessions"] = row["valid_sessions"]
        result["sessions_per_100"] = sessions_per_100(row["valid_sessions"], subscription_days)
    return result
