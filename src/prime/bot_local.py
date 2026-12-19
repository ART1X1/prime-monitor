"""Локальный запуск ПРАЙМ из Telegram.ipynb или терминала."""
import json
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values, load_dotenv

from . import bot_jobs as jobs, bot_menu, project_state as state, telegram_bot as tg
from .bot_report import quality_text, event_text
from .business_report import build_business_report
from .config import load_settings, DEFAULT_REPLAY_START, DEFAULT_REPLAY_END
from .project_logging import setup_logging

ROOT = Path(__file__).resolve().parents[2]


def secret(kind):
    if os.getenv("PRIME_NOTEBOOK") == "1":
        print("PRIME_INPUT_" + kind, flush=True)
        return sys.stdin.readline().strip()
    label = "Токен BotFather" if kind == "TOKEN" else "Строка подключения из /db"
    return getpass(label + " (ввод скрыт) ").strip()


def options():
    mode = os.getenv("PRIME_MODE", "preview")
    if mode not in ("live", "demo", "preview"):
        raise ValueError("Укажи режим live, demo или preview.")
    os.environ.setdefault("PRIME_REPLAY_START", "2026-03-01")
    os.environ.setdefault("PRIME_REPLAY_END", "2026-08-31")
    cfg = load_settings(ROOT / ".env")
    if not DEFAULT_REPLAY_START <= cfg.replay_start <= cfg.replay_end <= DEFAULT_REPLAY_END:
        raise ValueError("Даты утренних отчётов должны быть между 07.01.2025 и 31.08.2026.")
    jobs.send_time()
    jobs.automatic()
    return mode


def read_examples(previous=None):
    reports = {}
    paths = []
    archive = os.getenv("PRIME_ARCHIVE_DB", "")
    if archive:
        path = Path(archive).expanduser()
        if not path.is_file():
            raise ValueError("Проверь путь к архиву PRIME_ARCHIVE_DB.")
        paths.append(path)
    if previous:
        paths.append(previous / "data/monitoring.sqlite")
    paths.append(state.database_path())
    for path in paths:
        if path.is_file():
            reports.update(jobs.archive(path))
    if not reports:
        data = json.loads((ROOT / "tests/fixtures/business_example.json").read_text(encoding="utf-8"))
        report = build_business_report("2026-06-08", data["days"], data.get("inflation_rows"))
        report.update(source="offline_input", quality_checks=[], anomaly_events=[])
        reports["2026-06-08"] = report
        print("Используется учебный пример с условными числами за 8 июня.", flush=True)
    return reports


def preview(reports):
    day = os.getenv("PRIME_PREVIEW_DATE", "").strip()
    if not day:
        day = "2026-07-15" if "2026-07-15" in reports else max(reports)
    period = os.getenv("PRIME_PREVIEW_PERIOD", "week")
    if period not in ("day", "week"):
        raise ValueError("Период должен быть day или week.")
    if day not in reports:
        raise ValueError("Доступные даты для preview — " + ", ".join(sorted(reports)))
    r = reports[day]
    text, keys = bot_menu.render(r, period)
    for part in [text, quality_text(r)] + [event_text(e) for e in r.get("anomaly_events", [])]:
        if part:
            print(part.replace("<b>", "").replace("</b>", ""), end="\n\n")
    for row in keys["inline_keyboard"]:
        print("  ".join("[" + key["text"] + "]" for key in row))


@contextmanager
def previous_lock(previous):
    lock = previous / "data/telegram-poll-lock.sqlite" if previous else None
    if not lock or not lock.is_file():
        yield
        return
    with closing(sqlite3.connect(lock.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise ValueError("Останови старого бота кнопкой ■ в прежнем ноутбуке и повтори запуск.") from None
        yield


def import_history(previous):
    target = state.database_path()
    if not previous or target.exists():
        return
    source = previous / "data/monitoring.sqlite"
    if not source.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent) as f:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(f.name)) as new:
                old.backup(new)
                if new.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("Не удалось проверить историю. Исходная копия сохранена.")
        os.link(f.name, target)
    print("Сохранённые отчёты и очередь перенесены в новую папку.", flush=True)


def credentials(previous, live):
    if previous:
        old = dotenv_values(previous / ".env", interpolate=False)
        for key in ("PRIME_TELEGRAM_TOKEN", "PRIME_TELEGRAM_CHAT_ID"):
            if not os.getenv(key) and old.get(key):
                os.environ[key] = old[key]
    if live:
        path = os.getenv("PRIME_COURSE_ENV")
        dsn = os.getenv("PRIME_DSN", "").strip()
        if not dsn or "ЛОГИН" in dsn:
            dsn = (dotenv_values(Path(path).expanduser()).get("PRIME_DSN") if path else "") or ""
        if not dsn or "ЛОГИН" in dsn:
            dsn = secret("DSN")
        if not dsn or "://" not in dsn or "ЛОГИН" in dsn:
            raise ValueError("Не заполнена строка подключения из /db.")
        os.environ["PRIME_DSN"] = dsn
        os.environ.setdefault("PGCONNECT_TIMEOUT", "20")
        os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
    again = os.getenv("PRIME_LINK_AGAIN", "False").lower() == "true"
    if again or not os.getenv("PRIME_TELEGRAM_TOKEN") or not os.getenv("PRIME_TELEGRAM_CHAT_ID"):
        token = secret("TOKEN") if again else os.getenv("PRIME_TELEGRAM_TOKEN") or secret("TOKEN")
        if not token:
            raise ValueError("Привязка отменена. Токен не введён.")
        tg.link(token)
    tg.owner()


def start():
    os.chdir(ROOT)
    os.umask(0o077)
    load_dotenv(ROOT / ".env", interpolate=False)
    mode = options()
    folder = os.getenv("PRIME_PREVIOUS_PROJECT")
    previous = Path(folder).expanduser().resolve() if folder else None
    if previous == ROOT or (previous and not previous.is_dir()):
        raise ValueError("Проверь путь к предыдущей копии PRIME_PREVIOUS_PROJECT.")
    if mode == "preview":
        preview(read_examples(previous))
        return
    try:
        import truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass
    with previous_lock(previous):
        saved = None
        if mode == "demo":
            saved = read_examples(previous)
            os.environ["PRIME_STATE_DB"] = "data/telegram_demo.sqlite"
        else:
            import_history(previous)
        setup_logging()
        jobs.init()
        with tg.lock("local-launch"):
            credentials(previous, mode == "live")
            if saved is not None:
                print("Демо · сохранённых дат", len(saved), "· база и рассылка отключены.", flush=True)
            else:
                count, next_day = jobs.progress()
                print("LIVE · утренних отчётов доставлено", count, flush=True)
                if not jobs.automatic() or jobs.get_value("paused") == "1":
                    print("Только запросы. Автоматическая отправка выключена или на паузе.", flush=True)
                elif next_day:
                    print("Рассылка в", jobs.send_time(), "МСК · следующая дата", next_day, flush=True)
                else:
                    print("Учебная история завершена. Даты в календаре доступны.", flush=True)
            tg.poll(saved)


if __name__ == "__main__":
    try:
        start()
    except KeyboardInterrupt:
        print("Бот остановлен.")
    except (ConnectionError, ValueError) as exc:
        text = str(exc)
        if any(marker in text.lower() for marker in ("://", "@", "password", "postgres", "token=")):
            text = "Проверь настройки доступа."
        sys.exit(text)
    except Exception as exc:
        sys.exit("Ошибка запуска (" + type(exc).__name__ + "). Проверь настройки и журнал в logs.")
