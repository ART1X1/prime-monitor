from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import sqlite3


from .config import load_settings


DB_PATH = None


def connect():
    path = DB_PATH if DB_PATH is not None else load_settings().state_db
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_days (
                report_date TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL,
                report_date TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                error TEXT
            )
            """
        )


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def start_run(mode, report_date=None):
    init_db()
    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO runs (mode, report_date, started_at, status)
            VALUES (?, ?, ?, ?)
            """,
            (
                mode,
                report_date.isoformat() if report_date else None,
                utc_now(),
                "running",
            ),
        )
        return cursor.lastrowid


def finish_run(run_id):
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            UPDATE runs
            SET finished_at = ?, status = ?, error = NULL
            WHERE run_id = ?
            """,
            (utc_now(), "success", run_id),
        )


def fail_run(run_id, error):
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            UPDATE runs
            SET finished_at = ?, status = ?, error = ?
            WHERE run_id = ?
            """,
            (utc_now(), "failed", str(error), run_id),
        )


def mark_processed(report_date):
    init_db()
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO processed_days (report_date, processed_at)
            VALUES (?, ?)
            ON CONFLICT(report_date) DO UPDATE SET
                processed_at = excluded.processed_at
            """,
            (report_date.isoformat(), utc_now()),
        )


def is_processed(report_date):
    init_db()
    with closing(connect()) as conn, conn:
        row = conn.execute(
            """
            SELECT 1
            FROM processed_days
            WHERE report_date = ?
            """,
            (report_date.isoformat(),),
        ).fetchone()
    return row is not None


def next_unprocessed_date(start_date, end_date):
    init_db()
    with closing(connect()) as conn, conn:
        rows = conn.execute(
            """
            SELECT report_date
            FROM processed_days
            WHERE report_date >= ?
              AND report_date <= ?
            """,
            (start_date.isoformat(), end_date.isoformat()),
        ).fetchall()

    processed_dates = {date.fromisoformat(row["report_date"]) for row in rows}
    current_date = start_date

    while current_date <= end_date:
        if current_date not in processed_dates:
            return current_date
        current_date += timedelta(days=1)

    return None


def recent_runs(limit=20):
    init_db()
    with closing(connect()) as conn, conn:
        rows = conn.execute(
            """
            SELECT
                run_id,
                mode,
                report_date,
                started_at,
                finished_at,
                status,
                error
            FROM runs
            ORDER BY run_id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    return [dict(row) for row in rows]
