"""Адаптер локальной выгрузки команды для бизнес-отчёта."""
import sqlite3
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory


def read_daily(path, start, end, *, confirmed=False):
    rows = []
    with closing(sqlite3.connect(path)) as conn:
        day = start
        while day < end:
            next_day = day + timedelta(days=1)
            lo = day.isoformat() + 'T00:00:00.000000+00:00'
            hi = next_day.isoformat() + 'T00:00:00.000000+00:00'
            payments = conn.execute('select amount, status from payments where paid_at >= ? and paid_at < ?', (lo, hi)).fetchall()
            successful = [Decimal(amount) for amount, status in payments if status == 'success']
            revenue = sum(successful, Decimal(0)) * 100
            valid = revenue.is_finite() and revenue == revenue.to_integral_value() and all(x.is_finite() and x >= 0 for x in successful)
            active = conn.execute('select count(*) from subscriptions where started_at < ? and (ended_at is null or ended_at >= ?)', (hi, hi)).fetchone()[0]
            sessions = conn.execute('select valid_sessions from sessions where day = ?', (day.isoformat(),)).fetchone()
            rows.append(dict(date=day.isoformat(), attempts=len(payments), successful=len(successful), revenue_minor=int(revenue) if valid else None, active_end=active, sessions=sessions[0] if sessions else None, payments_ok=confirmed and valid, subscriptions_ok=confirmed))
            day = next_day
    return rows


def load_live_report(report_date, *, confirmed=False, inflation_rows=None):
    from .load import load_period
    from .business_report import build_business_report
    from .service_usage import load_service_usage
    from .churn import load_churn
    start = report_date - timedelta(days=14)
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'prime.sqlite'
        load_period(start, report_date, db_path=path)
        rows = read_daily(path, start, report_date, confirmed=confirmed)
        result = build_business_report(report_date, rows, inflation_rows, usage_loader=load_service_usage, churn_loader=load_churn)
    result['source'] = 'live_postgresql'
    result['factor_analysis']['source'] = 'live_postgresql'
    return result
