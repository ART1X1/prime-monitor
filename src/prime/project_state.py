from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import sqlite3
import json


from .config import load_settings


DB_PATH = None


class ReplayBusyError(RuntimeError):
    pass


def database_path():
    return (DB_PATH if DB_PATH is not None else load_settings().state_db).resolve()


def connect():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def replay_lock():
    """Исключает параллельные replay для одной локальной базы.

    Отдельный файл блокировки SQLite не мешает записи в основную БД.
    При аварийном завершении процесса SQLite освобождает блокировку.
    """
    path = database_path()
    lock_path = path.with_name(path.name + ".replay-lock.sqlite")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(lock_path, timeout=0)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ReplayBusyError("Другой процесс replay уже выполняется") from None
            raise
        try:
            yield
        finally:
            conn.rollback()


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

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS factor_results (
                report_date TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS business_results (
                report_date TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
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


def _write_factor_analysis(conn, result, report_date):
    if result.get("report_date") != report_date:
        raise ValueError("Дата факторного анализа не совпадает с датой запуска")
    if result.get("status") not in {"ok", "unavailable"}:
        raise ValueError("Неизвестный статус факторного анализа")
    conn.execute(
        """
        INSERT INTO factor_results (report_date, payload, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(report_date) DO UPDATE SET
            payload = excluded.payload,
            updated_at = excluded.updated_at
        """,
        (report_date, json.dumps(result, ensure_ascii=False, allow_nan=False), utc_now()),
    )


def save_factor_analysis(result):
    """Сохранение результата отдельного офлайн-расчёта."""
    report_date = date.fromisoformat(result["report_date"]).isoformat()
    init_db()
    with closing(connect()) as conn, conn:
        _write_factor_analysis(conn, result, report_date)


def list_factor_dates():
    init_db()
    with closing(connect()) as conn:
        return [row["report_date"] for row in conn.execute(
            "SELECT report_date FROM factor_results ORDER BY report_date DESC"
        )]


def get_factor_analysis(report_date):
    if isinstance(report_date, date):
        report_date = report_date.isoformat()
    init_db()
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT payload FROM factor_results WHERE report_date = ?",
            (report_date,),
        ).fetchone()
    return json.loads(row["payload"]) if row else None


def _write_business_report(conn, result, report_date):
    if result.get("report_date") != report_date:
        raise ValueError("Дата бизнес-отчёта не совпадает с датой запуска")
    factor = result["factor_analysis"]
    _write_factor_analysis(conn, factor, report_date)
    conn.execute(
        """
        INSERT INTO business_results (report_date, payload, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(report_date) DO UPDATE SET
            payload = excluded.payload,
            updated_at = excluded.updated_at
        """,
        (report_date, json.dumps(result, ensure_ascii=False, allow_nan=False), utc_now()),
    )


def save_business_report(result):
    """Сохранить бизнес-отчёт и факторный анализ одной транзакцией."""
    report_date = date.fromisoformat(result["report_date"]).isoformat()
    init_db()
    with closing(connect()) as conn, conn:
        _write_business_report(conn, result, report_date)


def list_business_dates():
    init_db()
    with closing(connect()) as conn:
        return [row["report_date"] for row in conn.execute(
            "SELECT report_date FROM business_results ORDER BY report_date DESC"
        )]


def get_business_report(report_date):
    if isinstance(report_date, date):
        report_date = report_date.isoformat()
    init_db()
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT payload FROM business_results WHERE report_date = ?", (report_date,),
        ).fetchone()
    return json.loads(row["payload"]) if row else None


def finish_run(run_id, factor_result=None, business_result=None):
    with closing(connect()) as conn, conn:
        if factor_result is not None or business_result is not None:
            row = conn.execute(
                "SELECT report_date FROM runs WHERE run_id = ? AND status = 'running'",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Запуск не находится в состоянии running")
            if business_result is not None:
                _write_business_report(conn, business_result, row["report_date"])
            else:
                _write_factor_analysis(conn, factor_result, row["report_date"])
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


def recover_interrupted_replays():
    """Вызывать только после получения replay_lock."""
    init_db()
    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            """
            UPDATE runs
            SET finished_at = ?, status = 'failed', error = ?
            WHERE mode = 'replay' AND status = 'running'
            """,
            (utc_now(), "Interrupted before completion"),
        )
        return cursor.rowcount


def complete_replay(run_id, report_date, factor_result=None, business_result=None):
    """Отметка даты и успешный статус фиксируются вместе или не фиксируются вовсе."""
    finished_at = utc_now()
    with closing(connect()) as conn, conn:
        if business_result is not None:
            _write_business_report(conn, business_result, report_date.isoformat())
        elif factor_result is not None:
            _write_factor_analysis(conn, factor_result, report_date.isoformat())
        conn.execute(
            """
            INSERT INTO processed_days (report_date, processed_at)
            VALUES (?, ?)
            """,
            (report_date.isoformat(), finished_at),
        )
        cursor = conn.execute(
            """
            UPDATE runs
            SET finished_at = ?, status = 'success', error = NULL
            WHERE run_id = ? AND mode = 'replay'
              AND status = 'running' AND report_date = ?
            """,
            (finished_at, run_id, report_date.isoformat()),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Replay не находится в состоянии running для этой даты")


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
