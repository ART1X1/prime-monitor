"""Telegram Bot API. Доступ только владельцу в личном чате."""
from contextlib import contextmanager, closing
from datetime import datetime
from getpass import getpass
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import set_key

from . import bot_jobs as jobs
from . import bot_menu as menu
from . import project_state as state
from .config import load_settings

log = logging.getLogger("prime_monitor")


def api(method, retry_limit=True, **body):
    token = os.environ.get("PRIME_TELEGRAM_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("Нужен новый токен BotFather. Запусти python bot.py link.")
    req = Request("https://api.telegram.org/bot" + token + "/" + method,
                  data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=body.get("timeout", 0) + 20) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            result = json.loads(exc.read())
        except (ValueError, OSError):
            result = {"error_code": exc.code}
    except (OSError, URLError, ValueError):
        raise ConnectionError("Telegram недоступен. Проверь интернет и доступ к API.") from None
    if result.get("ok"):
        return result["result"]
    code = result.get("error_code")
    if method == "editMessageText" and "message is not modified" in result.get("description", "").lower():
        return None
    if code == 429:
        delay = int(result.get("parameters", {}).get("retry_after", 5))
        if retry_limit and 0 <= delay <= 120:
            time.sleep(delay + 1)
            return api(method, retry_limit=False, **body)
        raise ConnectionError("Telegram ограничил частоту сообщений.")
    if code in (401, 404):
        raise ValueError("Telegram не принял токен. Выпусти новый в BotFather и повтори привязку.")
    if code == 409:
        raise ValueError("Останови второй экземпляр бота и проверь, отключён ли webhook.")
    if code == 403:
        raise ValueError("Разблокируй бота в Telegram и нажми «Старт».")
    raise ConnectionError(f"Ошибка Telegram при вызове {method} ({code}).")


def send(chat, text, buttons=None):
    data = dict(chat_id=chat, text=text, parse_mode="HTML")
    if buttons:
        data["reply_markup"] = buttons
    return api("sendMessage", **data)


def updates(offset, timeout=15):
    return api("getUpdates", offset=offset, timeout=timeout, limit=10,
               allowed_updates=["message", "callback_query"])


def owner():
    chat = load_settings().telegram_chat_id
    if not chat or not chat.isdigit() or int(chat) < 1:
        raise ValueError("Сначала выполни привязку личного чата через python bot.py link.")
    return int(chat)


def link(secret=None):
    if secret is None:
        secret = getpass("Вставь НОВЫЙ токен BotFather и нажми Enter. Символы скрыты: ").strip()
    os.environ["PRIME_TELEGRAM_TOKEN"] = secret
    me = api("getMe")
    if api("getWebhookInfo").get("url"):
        raise ValueError("У бота настроен webhook. Для этого проекта нужен бот без webhook.")
    code = secrets.token_hex(5)
    print("Открой личный чат с @" + me["username"] + " и в течение пяти минут отправь команду")
    print("/start " + code, flush=True)
    offset = 0
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        for update in updates(offset):
            offset = update["update_id"] + 1
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            if chat.get("type") != "private" or chat.get("id") != msg.get("from", {}).get("id"):
                continue
            if msg.get("text", "").strip() != "/start " + code:
                continue
            path = Path(".env")
            path.touch(mode=0o600, exist_ok=True)
            path.chmod(0o600)
            set_key(str(path), "PRIME_TELEGRAM_TOKEN", secret, quote_mode="always")
            set_key(str(path), "PRIME_TELEGRAM_CHAT_ID", str(chat["id"]), quote_mode="always")
            path.chmod(0o600)
            os.environ["PRIME_TELEGRAM_CHAT_ID"] = str(chat["id"])
            print("Личный чат привязан.", flush=True)
            return
    raise ValueError("Время привязки истекло. Запусти link ещё раз.")


def handle(update, chat_id, saved):
    callback = update.get("callback_query")
    message = callback.get("message", {}) if callback else update.get("message", {})
    author = (callback or message).get("from", {}).get("id")
    target = message.get("chat", {})
    if target.get("type") != "private" or target.get("id") != chat_id or author != chat_id:
        return
    if callback:
        try:
            api("answerCallbackQuery", callback_query_id=callback["id"])
        except ConnectionError:
            pass
        action = callback.get("data", "")
    else:
        text = message.get("text", "")
        if text.startswith("/start "):
            return
        action = menu.action_text(text)

    preserve = action.startswith("open:")
    if preserve:
        action = action[5:]

    def edit(text, buttons):
        if not callback or preserve:
            return send(chat_id, text, buttons)
        try:
            return api("editMessageText", chat_id=chat_id, message_id=message["message_id"],
                       text=text, parse_mode="HTML", reply_markup=buttons or {"inline_keyboard":[]})
        except ConnectionError:
            return send(chat_id, text, buttons)

    menu.answer(action, chat_id, saved, send, edit)


@contextmanager
def lock(name):
    folder = state.database_path().parent
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / (name + ".sqlite"), timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise ValueError("Этот процесс уже запущен. Останови его перед повторным запуском.") from None
        yield


def morning_card(report, period):
    text, keys = menu.render(report, period)
    for row in keys["inline_keyboard"]:
        for button in row:
            button["callback_data"] = "open:" + button["callback_data"]
    return text, keys


def daily(chat_id):
    with lock("telegram-morning-lock"):
        return jobs.morning(chat_id, send, morning_card)


def poll(saved=None):
    chat_id = owner()
    me = api("getMe")
    if api("getWebhookInfo").get("url"):
        raise ValueError("Для получения кнопок нужно отключить действующий webhook.")
    key = "offset:" + str(me["id"])
    offset = int(jobs.get_value(key) or 0)
    retry_at = 0
    with lock("telegram-poll-lock"):
        print("Бот @" + me["username"] + " работает. Отправь ему /start. Для остановки нажми ■.", flush=True)
        while True:
            now = datetime.now(jobs.MSK)
            if saved is None and time.monotonic() >= retry_at and jobs.due(now):
                try:
                    daily(chat_id)
                except Exception as exc:
                    log.error("Утренний запуск отложен (%s)", type(exc).__name__)
                    retry_at = time.monotonic() + 900
            try:
                wait = jobs.poll_wait(datetime.now(jobs.MSK)) if saved is None else 15
                batch = updates(offset, wait)
            except ConnectionError:
                log.warning("Нет ответа Telegram. Повтор через 10 секунд.")
                time.sleep(10)
                continue
            for update in batch:
                try:
                    handle(update, chat_id, saved)
                except Exception as exc:
                    log.error("Ошибка обработки кнопки (%s)", type(exc).__name__)
                    try:
                        send(chat_id, "Не удалось показать отчёт. Повтори запрос немного позже.", menu.keyboard([menu.key("Меню", "home")]))
                    except (ConnectionError, ValueError):
                        log.error("Не удалось уведомить владельца.")
                offset = update["update_id"] + 1
                jobs.set_value(key, offset)
