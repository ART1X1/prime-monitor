"""Загрузка отчёта, повтор после обрыва связи и журнал отправки."""
import json
import logging
import os
import sqlite3
import time
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

from . import project_state as state
from . import project_cli as cli
from .bot_report import event_text, quality_text, stamp
from .config import load_settings

MSK = timezone(timedelta(hours=3))
log = logging.getLogger("prime_monitor")


def init():
    state.init_db()
    with closing(state.connect()) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS bot_mornings (
            morning TEXT PRIMARY KEY, target TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS bot_sent (
            chat TEXT, tag TEXT, sent_at TEXT NOT NULL, PRIMARY KEY(chat, tag));
        CREATE TABLE IF NOT EXISTS bot_values (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)


def get_value(name):
    with closing(state.connect()) as db:
        row = db.execute("SELECT value FROM bot_values WHERE name=?", (name,)).fetchone()
        return row[0] if row else None


def set_value(name, value):
    with closing(state.connect()) as db, db:
        db.execute("INSERT OR REPLACE INTO bot_values VALUES (?,?)", (name, str(value)))


def archive(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError("Не найден файл с результатами. Проверь PRIME_ARCHIVE_DB.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT report_date,payload FROM business_results ORDER BY report_date")
        return {day: json.loads(raw) for day, raw in rows}


def interrupted(exc):
    parts = []
    codes = set()
    for _ in range(10):
        if exc is None:
            break
        parts.append(str(exc).lower())
        codes.add(getattr(exc, "sqlstate", None))
        exc = getattr(exc, "orig", None) or exc.__cause__ or exc.__context__
    text = " ".join(parts)
    if {"28000", "28P01"} & codes or any(word in text for word in (
            "password authentication", "authentication failed", "no password supplied",
            "permission denied", "certificate verify", "pg_hba.conf", "invalid password")):
        return False
    return bool({"08001", "08003", "08006", "53300", "57P01", "57P02", "57P03"} & codes) or any(
        tag in text for tag in ("server closed the connection", "connection reset", "connection lost",
                              "ssl connection has been closed", "connection timed out",
                              "connection timeout", "broken pipe", "eof detected", "too many clients"))


def calculate(day, replay=False):
    for attempt in range(3):
        try:
            with redirect_stdout(StringIO()):
                if replay:
                    cli.run_replay(day, day)
                else:
                    cli.run_report(day, "day")
            return
        except Exception as exc:
            if attempt == 2 or not interrupted(exc):
                raise
            delay = (15, 45)[attempt]
            log.warning("Обрыв связи за %s. Повтор через %s с", day, delay)
            time.sleep(delay)


def report_for(day, saved=None, replay=False):
    if saved is not None:
        return saved.get(day.isoformat())
    if replay:
        if state.next_unprocessed_date(day, day) is not None:
            calculate(day, replay=True)
    else:
        existing = state.get_business_report(day)
        if not existing or existing.get("source") != "live_postgresql":
            calculate(day)
    report = state.get_business_report(day)
    if not report or report.get("source") != "live_postgresql":
        raise RuntimeError("Нет подтверждённого отчёта")
    checks = report.get("quality_checks", [])
    failed = sorted({c["code"] for c in checks if not c["passed"]})
    log.info("Отчёт %s, дней с проверками %d, пройдено %d из %d, замечания %s, аномалий %d, инфляция %s",
             day, len({c["date"] for c in checks}), sum(c["passed"] for c in checks),
             len(checks), ", ".join(failed) or "нет", len(report.get("anomaly_events", [])),
             report.get("inflation", {}).get("status", "неизвестно"))
    return report


def already_sent(chat, tag):
    with closing(state.connect()) as db:
        return db.execute("SELECT 1 FROM bot_sent WHERE chat=? AND tag=?", (str(chat), tag)).fetchone() is not None


def deliver(chat, tag, send, text, buttons=None, event=None):
    if already_sent(chat, tag):
        return
    send(chat, text, buttons)
    log.info("Telegram подтвердил отправку %s", tag)
    now = state.utc_now()
    with closing(state.connect()) as db, db:
        db.execute("INSERT OR IGNORE INTO bot_sent VALUES (?,?,?)", (str(chat), tag, now))
        if event:
            db.execute("UPDATE notification_queue SET sent_at=? WHERE rule=? AND data_date=? AND sent_at IS NULL",
                       (now, event["rule"], event["data_date"]))


def notices(chat, report, send, saved=None):
    issues = [c for c in report.get("quality_checks", [])
              if not c["passed"] and c["code"] not in ("similar_charges", "session_order")]
    new = [c for c in issues if not already_sent(chat, "quality:" + c["date"])]
    if new:
        send(chat, quality_text(report, checks=new), None)
        log.info("Telegram подтвердил предупреждение о качестве за %s", sorted({c["date"] for c in new}))
        with closing(state.connect()) as db, db:
            for day in {c["date"] for c in new}:
                db.execute("INSERT OR IGNORE INTO bot_sent VALUES (?,?,?)",
                           (str(chat), "quality:" + day, state.utc_now()))
    if saved is not None:
        days = {(e["rule"], e["data_date"]) for r in saved.values() for e in r.get("anomaly_events", [])}
        for e in report.get("anomaly_events", []):
            first = date.fromisoformat(e["data_date"])
            while (e["rule"], (first - timedelta(days=1)).isoformat()) in days:
                first -= timedelta(days=1)
            deliver(chat, "demo:" + e["rule"] + str(first), send, event_text(e))
    else:
        with closing(state.connect()) as db:
            pending = db.execute("SELECT payload FROM notification_queue WHERE sent_at IS NULL "
                                 "AND report_date=? ORDER BY rule", (report["report_date"],)).fetchall()
        for row in pending:
            e = json.loads(row[0])
            deliver(chat, e["rule"] + ":" + e["data_date"], send, event_text(e), event=e)


def recent_alerts(saved, limit=10):
    if saved is not None:
        return [(d, saved[d]["anomaly_events"]) for d in sorted(saved, reverse=True)
                if saved[d].get("anomaly_events")][:limit]
    with closing(state.connect()) as db:
        rows = db.execute("""
            SELECT report_date, json_extract(payload, '$.anomaly_events')
            FROM business_results
            WHERE json_array_length(payload, '$.anomaly_events') > 0
            ORDER BY report_date DESC LIMIT ?
        """, (limit,))
        return [(d, json.loads(events)) for d, events in rows]


def progress():
    config = load_settings()
    with closing(state.connect()) as db:
        count = db.execute("SELECT COUNT(DISTINCT target) FROM bot_mornings WHERE done=1").fetchone()[0]
        pending = db.execute("SELECT target FROM bot_mornings WHERE done=0 ORDER BY morning LIMIT 1").fetchone()
    target = pending[0] if pending else state.next_unprocessed_date(config.replay_start, config.replay_end)
    return count, str(target) if target else None


def morning_target(today):
    config = load_settings()
    with closing(state.connect()) as db:
        pending = db.execute("SELECT morning,target FROM bot_mornings WHERE done=0 ORDER BY morning LIMIT 1").fetchone()
        if pending:
            return tuple(pending)
        if db.execute("SELECT 1 FROM bot_mornings WHERE morning=?", (today,)).fetchone():
            return None
    d = state.next_unprocessed_date(config.replay_start, config.replay_end)
    if not d:
        set_value("end_checked", today)
        log.info("Конец истории ПРАЙМ. Нет дат для обработки.")
        return None
    with closing(state.connect()) as db, db:
        db.execute("INSERT INTO bot_mornings(morning,target) VALUES (?,?)", (today, str(d)))
    return today, str(d)


def morning(chat, send, render, today=None):
    today = today or datetime.now(MSK).date().isoformat()
    job = morning_target(today)
    if not job:
        return
    scheduled, target = job
    log.info("Утренний запуск %s, дата отчёта %s", today, target)
    try:
        report = report_for(date.fromisoformat(target), replay=True)
    except Exception as exc:
        log.error("Ошибка расчёта %s (%s)", target, type(exc).__name__)
        deliver(chat, "error:" + today + target, send,
                "⚠️ Не удалось собрать отчёт на " + stamp(target) + ". Дата сохранена для повтора. Проверьте подключение и журнал.")
        raise
    text, keys = render(report, "day")
    deliver(chat, "morning:" + target, send, text, keys)
    with closing(state.connect()) as db:
        completed = db.execute("SELECT COUNT(DISTINCT target) FROM bot_mornings WHERE done=1").fetchone()[0]
    if (completed + 1) % 7 == 0:
        weekly, keys = render(report, "week")
        deliver(chat, "week:" + target, send, weekly, keys)
    notices(chat, report, send)
    with closing(state.connect()) as db, db:
        db.execute("UPDATE bot_mornings SET done=1 WHERE morning=?", (scheduled,))
        if scheduled != today:
            db.execute("INSERT OR IGNORE INTO bot_mornings VALUES (?,?,1)", (today, target))
    log.info("Отчёт за %s доставлен", target)
    return target


def send_time():
    value = os.getenv("PRIME_SEND_TIME", "09:00").strip()
    try:
        parsed = datetime.strptime(value, "%H:%M")
        if parsed.strftime("%H:%M") == value:
            return value
    except ValueError:
        pass
    raise ValueError("Для времени рассылки нужен формат ЧЧ:ММ, например 09:00.")


def automatic():
    value = os.getenv("PRIME_AUTO_SEND", "true").strip().lower()
    if value not in ("true", "false", "1", "0"):
        raise ValueError("Для автоматической рассылки укажи True или False.")
    return value in ("true", "1")


def poll_wait(now):
    hour, minute = map(int, send_time().split(":"))
    seconds = (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - now).total_seconds()
    return max(1, int(seconds)) if 0 < seconds < 15 else 15


def due(now):
    today = now.date().isoformat()
    if not automatic() or now.strftime("%H:%M") < send_time():
        return False
    if get_value("paused") == "1" or get_value("end_checked") == today:
        return False
    with closing(state.connect()) as db:
        return not db.execute("SELECT 1 FROM bot_mornings WHERE morning=? AND done=1", (today,)).fetchone()
