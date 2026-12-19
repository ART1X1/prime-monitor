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

        conn.execute("""
            CREATE TABLE IF NOT EXISTS quality_history (
                report_date TEXT NOT NULL,
                data_date TEXT NOT NULL,
                code TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (report_date, data_date, code)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS anomaly_events (
                rule TEXT NOT NULL,
                data_date TEXT NOT NULL,
                report_date TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (rule, data_date)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_incident_days (
                rule TEXT NOT NULL,
                data_date TEXT NOT NULL,
                PRIMARY KEY (rule, data_date)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_queue (
                rule TEXT NOT NULL,
                data_date TEXT NOT NULL,
                report_date TEXT NOT NULL,
                payload TEXT NOT NULL,
                sent_at TEXT,
                PRIMARY KEY (rule, data_date)
            )
        """)


def _write_history(conn, result, report_date, *, enqueue=False):
    """Одна транзакция с отчётом. История событий не зависит от отправки."""
    # Для повторного отчёта отображаем актуальный набор проверок, а не
    # устаревшие флаги. История по другим отчётным датам остаётся.
    conn.execute("DELETE FROM quality_history WHERE report_date = ?", (report_date,))
    for check in result.get("quality_checks", []):
        conn.execute("""
            INSERT INTO quality_history VALUES (?, ?, ?, ?)
            ON CONFLICT(report_date, data_date, code) DO UPDATE SET payload=excluded.payload
        """, (report_date, check["date"], check["code"], json.dumps(check, ensure_ascii=False, allow_nan=False)))
    warnings = []
    for event in result.get("anomaly_events", []):
        day = event["data_date"]
        rule = event["rule"]
        payload = json.dumps(event, ensure_ascii=False, allow_nan=False)
        conn.execute("""
            INSERT INTO anomaly_events VALUES (?, ?, ?, ?)
            ON CONFLICT(rule, data_date) DO NOTHING
        """, (rule, day, report_date, payload))
        if not enqueue:
            continue
        # Проверяем весь непрерывный инцидент, в обе стороны от дня.
        # Сама история без записи в очереди не блокирует первое предупреждение.
        conn.execute("INSERT OR IGNORE INTO notification_incident_days VALUES (?, ?)", (rule, day))
        event_days = {date.fromisoformat(r[0]) for r in conn.execute(
            "SELECT data_date FROM notification_incident_days WHERE rule = ?", (rule,))}
        notified = {date.fromisoformat(r[0]) for r in conn.execute(
            "SELECT data_date FROM notification_queue WHERE rule = ?", (rule,))}
        left = right = date.fromisoformat(day)
        while left - timedelta(days=1) in event_days:
            left -= timedelta(days=1)
        while right + timedelta(days=1) in event_days:
            right += timedelta(days=1)
        if any(left <= d <= right for d in notified):
            continue
        conn.execute("INSERT INTO notification_queue VALUES (?, ?, ?, ?, NULL)",
                     (rule, day, report_date, payload))
        warnings.append(event["detail"])
    result["warnings"] = warnings


def quality_history(report_date):
    init_db()
    with closing(connect()) as conn:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM quality_history WHERE report_date = ? ORDER BY data_date, code",
            (str(report_date),))]


def anomaly_history(through=None):
    init_db()
    with closing(connect()) as conn:
        if through is None:
            rows = conn.execute("SELECT payload FROM anomaly_events ORDER BY data_date DESC, rule")
        else:
            rows = conn.execute("SELECT payload FROM anomaly_events WHERE report_date <= ? ORDER BY data_date DESC, rule",
                                (str(through),))
        return [json.loads(r[0]) for r in rows]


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


def _write_business_report(conn, result, report_date, *, enqueue=False):
    if result.get("report_date") != report_date:
        raise ValueError("Дата бизнес-отчёта не совпадает с датой запуска")
    _write_history(conn, result, report_date, enqueue=enqueue)
    if "_inputs" in result:
        from .source_storage import save_inputs
        save_inputs(conn, *result["_inputs"])
        result.pop("_inputs")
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
                "SELECT report_date, mode FROM runs WHERE run_id = ? AND status = 'running'",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Запуск не находится в состоянии running")
            if business_result is not None:
                _write_business_report(conn, business_result, row["report_date"], enqueue=row["mode"] == "report")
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
        if business_result is None:
            raise ValueError("Replay нельзя завершить без бизнес-отчёта")
        _write_business_report(conn, business_result, report_date.isoformat(), enqueue=True)
        conn.execute(
            """
            INSERT INTO processed_days (report_date, processed_at)
            VALUES (?, ?)
            ON CONFLICT(report_date) DO UPDATE SET processed_at = excluded.processed_at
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
            SELECT p.report_date
            FROM processed_days p
            JOIN business_results b ON b.report_date = p.report_date
            JOIN factor_results f ON f.report_date = p.report_date
            WHERE p.report_date >= ? AND p.report_date <= ?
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
