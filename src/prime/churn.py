"""Отток подписок ПРАЙМ за день или неделю."""

from datetime import datetime, time, timezone

from sqlalchemy import text

from .config import get_engine


CHURN_SQL = """
SELECT count(DISTINCT subscription_id) AS active_start,
       count(DISTINCT subscription_id) FILTER (WHERE ended_at < :end_at) AS churned
FROM prime.subscriptions
WHERE started_at < :start_at
  AND (ended_at IS NULL OR ended_at >= :start_at)
"""


def churn_rate(active_start, churned):
    """Доля завершившихся подписок среди активных на начало периода."""
    if active_start is None or churned is None:
        return None
    if active_start <= 0 or churned < 0 or churned > active_start:
        return None
    return churned / active_start


def load_churn(start, end, *, engine=None):
    """Посчитать отток с даты start включительно до даты end, не включая её."""
    if start >= end:
        raise ValueError("Конец периода должен быть позже начала.")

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
            result = connection.execute(text(CHURN_SQL), bounds).mappings().one()
    finally:
        if close_engine:
            engine.dispose()

    active_start = result["active_start"]
    churned = result["churned"]
    return {
        "active_start": active_start,
        "churned": churned,
        "churn_rate": churn_rate(active_start, churned),
    }
