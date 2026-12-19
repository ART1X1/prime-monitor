"""Локальная копия входных данных. Транзакцией управляет project_state."""
import json
import logging
from time import perf_counter


def save_inputs(conn, checked, subscriptions, rows):
    started = perf_counter()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS source_days (
            day TEXT PRIMARY KEY, attempts INTEGER, successful INTEGER,
            failed INTEGER, refunded INTEGER, revenue_minor INTEGER,
            payments_ok INTEGER, active_end INTEGER, subscriptions_ok INTEGER,
            valid_sessions INTEGER, payment_rows TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS source_subscriptions (
            subscription_id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, as_of TEXT
        )
    """)
    count = 0
    for day, row in rows.items():
        data = checked.get(day)
        raw = None
        if data is not None:
            # Одни сутки заменяются целиком. Копии из самого источника видны для разбора ошибок.
            raw = json.dumps([
                [p.payment_id, p.subscription_id, p.paid_at.isoformat(), str(p.amount), p.status]
                for p in data.payments
            ], ensure_ascii=False, separators=(",", ":"))
            count += len(data.payments)
        conn.execute("""
            INSERT INTO source_days VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(day) DO UPDATE SET
                attempts=excluded.attempts, successful=excluded.successful,
                failed=excluded.failed, refunded=excluded.refunded,
                revenue_minor=excluded.revenue_minor, payments_ok=excluded.payments_ok,
                active_end=excluded.active_end, subscriptions_ok=excluded.subscriptions_ok,
                valid_sessions=excluded.valid_sessions, payment_rows=excluded.payment_rows
            WHERE excluded.payment_rows IS NOT NULL OR source_days.payment_rows IS NULL
        """, (day.isoformat(), row["attempts"], row["successful"], row["failed"], row["refunded"],
              row["revenue_minor"] if row["payments_ok"] else None, row["payments_ok"],
              row.get("active_end"), row.get("subscriptions_ok"), row.get("sessions"), raw))
    as_of = max(checked).isoformat()
    conn.executemany("""
        INSERT INTO source_subscriptions VALUES (?,?,?,?)
        ON CONFLICT(subscription_id) DO UPDATE SET
            started_at=excluded.started_at, ended_at=excluded.ended_at, as_of=excluded.as_of
        WHERE excluded.as_of >= source_subscriptions.as_of
    """, ((str(s["subscription_id"]), s["started_at"].isoformat(),
           s["ended_at"].isoformat() if s["ended_at"] else None, as_of)
          for s in subscriptions if s["subscription_id"] is not None))
    logging.getLogger("prime_monitor").info(
        "Источник по %s. К записи подготовлено суток %d, платежей %d, подписок %d за %.2f с",
        as_of, len(rows), count, len(subscriptions), perf_counter() - started)
