"""Адаптер локальной выгрузки команды для бизнес-отчёта."""
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

# Полные месяцы для сравнения среднего платежа с инфляцией за июль 2026.
INFLATION_MONTHS = (
    (date(2025, 7, 1), date(2025, 8, 1)),
    (date(2026, 7, 1), date(2026, 8, 1)),
)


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


def load_windows(report_date):
    """14 суток отчёта и отдельно полные июль 2025 и июль 2026."""
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    recent = (report_date - timedelta(days=14), report_date)
    return (recent, *INFLATION_MONTHS)


def load_live_report(report_date, *, confirmed=False, inflation_rows=None):
    from .load import load_period
    from .business_report import build_business_report
    from .service_usage import load_service_usage
    from .churn import load_churn
    if isinstance(report_date, str):
        report_date = date.fromisoformat(report_date)
    windows = load_windows(report_date)
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'prime.sqlite'
        for start, end in windows:
            load_period(start, end, db_path=path)
        by_date = {}
        for index, (start, end) in enumerate(windows):
            # Июли нужны сравнению с инфляцией даже без отдельного подтверждения.
            month_confirmed = True if index else confirmed
            for row in read_daily(path, start, end, confirmed=month_confirmed):
                by_date[row['date']] = row
        rows = list(by_date.values())
        result = build_business_report(report_date, rows, inflation_rows, usage_loader=load_service_usage, churn_loader=load_churn)
    result['source'] = 'live_postgresql'
    result['factor_analysis']['source'] = 'live_postgresql'
    return result
