"""Кнопки выбора даты, периода и пояснений."""
import calendar
from time import perf_counter
from datetime import date, datetime, timedelta
from html import escape

from . import bot_jobs as jobs
from . import project_state as state
from .bot_report import HELP, event_text, factor_text, quality_text, report_text, stamp
from .config import DEFAULT_REPLAY_START as FIRST, DEFAULT_REPLAY_END as LAST, load_settings

MONTHS = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split()


def key(text, action):
    return {"text": text, "callback_data": action}


def keyboard(*rows):
    return {"inline_keyboard": list(rows)}


def menu(saved):
    if saved is not None:
        hint = "🧪 Тестовый режим  ·  дат в архиве " + str(len(saved)) + "\nУчебная база и рассылка отключены."
    elif not jobs.automatic():
        hint = "🟢 Рабочий режим  ·  отчёты по запросу. Рассылка отключена в настройках."
    elif jobs.get_value("paused") == "1":
        hint = "⏸ Рассылка на паузе. Отчёты по запросу доступны."
    else:
        hint = f"🟢 Рабочий режим  ·  сводка в {jobs.send_time()} по Москве."
    if saved is None:
        hint += "\nДаты отчётов с 07.01.2025 по 31.08.2026 включительно."
    example = "2026-07-15" if not saved or "2026-07-15" in saved else max(saved)
    text = ("<b>ПРАЙМ  ·  Мониторинг подписки</b>\n" + hint +
            "\n\n<b>За какое утро показать отчёт?</b>\nВыбери дату или напиши её сообщением, например <b>" + stamp(example) + "</b>."
            "\n\nДень сравним с предыдущими сутками, неделю — с предыдущими семью днями.")
    return text, keyboard([key("📅 Выбрать дату", "calendar"), key("📌 Примеры дат", "examples")],
                          [key("Последний отчёт", "last"), key("Сохранённые даты", "saved")],
                          [key("🚨 Аномалии", "alerts"), key("🕘 Рассылка", "schedule")],
                          [key("Как считаем показатели", "help")])


def examples(saved):
    choices = [
        ("2026-07-15", "Отчёт за день и неделю"),
        ("2026-03-02", "Изменение цены"),
        ("2026-04-16", "Пропуски в базе"),
        ("2026-08-23", "Массовые отмены"),
        ("2026-08-31", "Неполная выгрузка"),
    ]
    rows = [[key(stamp(d) + " · " + label, "pick:" + d)]
            for d, label in choices if saved is None or d in saved]
    if saved is not None and not rows:
        rows = [[key(stamp(d), "pick:" + d)] for d in sorted(saved)[-5:]]
    rows.append([key("Выбрать дату", "calendar"), key("Меню", "home")])
    return ("<b>Примеры дат</b>\nВыбери утро отчёта. За день покажем вчерашний результат, "
            "за неделю — последние семь полных суток. Предупреждения о пропусках ожидаемы.", keyboard(*rows))


def alerts(saved):
    found = jobs.recent_alerts(saved)
    lines = ["<b>🚨 Аномалии в сохранённых отчётах</b>"]
    rows = []
    if not found:
        lines.append("Пока нет сохранённых отчётов с аномалиями.")
    else:
        lines.append("Последние даты с отклонениями. Выбери утро отчёта, чтобы увидеть подробности.")
        for d, events in found:
            labels = list(dict.fromkeys(escape(e["detail"].split(" — ")[0][:64]) for e in events))
            lines.append("\n<b>" + stamp(d) + "</b>  ·  " + ", ".join(labels)[:170])
            rows.append([key("Открыть " + stamp(d), "events:" + d)])
    return "\n".join(lines), keyboard(*rows, [key("Меню", "home")])


def schedule(saved):
    rows = []
    lines = ["<b>🕘 Утренние отчёты</b>", f"Каждый день в {jobs.send_time()} по Москве.",
             "Каждое седьмое утро — дневная и недельная сводки.", ""]
    if saved is not None:
        lines.extend(["Тестовый режим. Автоматических сообщений нет.",
                      "Пример первой недели при старте 1 марта",
                      "1–6 марта  ·  по одной дневной сводке",
                      "7 марта  ·  день + неделя с 28 февраля по 6 марта"])
    elif not jobs.automatic():
        lines.append("Рассылка выключена в настройках. Чтобы включить её, укажи True в AUTO_SEND и перезапусти бота.")
    else:
        done, target = jobs.progress()
        paused = jobs.get_value("paused") == "1"
        lines.append("Утренних отчётов доставлено  ·  " + str(done))
        if target:
            lines.append("Следующая дата  ·  " + stamp(target))
            lines.append("Сводки  ·  " + ("день + неделя" if (done+1) % 7 == 0 else "день"))
            if paused:
                lines.append(f"\n⏸ Рассылка на паузе. После {jobs.send_time()} при возобновлении может сразу прийти один пропущенный отчёт.")
                rows.append([key("▶ Возобновить", "resume")])
            else:
                lines.append("\n🟢 Рассылка включена. Ручной выбор даты не меняет очередь.")
                rows.append([key("⏸ Поставить на паузу", "pause")])
        else:
            lines.append("Учебная история завершена. Отчёты в календаре доступны.")
    return "\n".join(lines), keyboard(*rows, [key("Меню", "home")])


def month_view(month, saved):
    first = date.fromisoformat(month + "-01")
    if not FIRST.replace(day=1) <= first <= LAST.replace(day=1):
        raise ValueError
    prev = first - timedelta(days=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    arrow = lambda label, d: key(label, "month:" + d.strftime("%Y-%m"))
    blank = key("·", "nothing")
    rows = [[arrow("‹", prev) if prev >= FIRST else blank,
             key(MONTHS[first.month-1] + " " + str(first.year), "months"),
             arrow("›", nxt) if nxt <= LAST else blank],
            [key(label, "nothing") for label in "Пн Вт Ср Чт Пт Сб Вс".split()]]
    for week in calendar.Calendar().monthdatescalendar(first.year, first.month):
        rows.append([key(str(d.day), "pick:" + str(d)) if d.month == first.month and FIRST <= d <= LAST
                     and (saved is None or str(d) in saved) else blank for d in week])
    rows.append([key("Другой месяц", "months"), key("Меню", "home")])
    hint = "\nТочками отмечены недоступные даты. См. «Сохранённые даты»." if saved is not None else ""
    return "<b>Дата утреннего отчёта</b>\nМожно ввести ДД.ММ.ГГГГ." + hint, keyboard(*rows)


def months(saved):
    rows = []
    for year in (2025, 2026):
        keys = []
        for m in range(1, 13):
            label = f"{year}-{m:02}"
            if label > str(LAST)[:7] or (saved is not None and not any(d.startswith(label) for d in saved)):
                continue
            keys.append(key(MONTHS[m-1][:3] + " " + str(year), "month:" + label))
        rows.extend(keys[i:i+3] for i in range(0, len(keys), 3))
    return "<b>Выбери месяц</b>", keyboard(*rows, [key("Меню", "home")])


def choose(day):
    d = str(day)
    text = (f"<b>Отчёт на утро {stamp(day)}</b>\n"
            f"День  {stamp(day-timedelta(days=1))} к {stamp(day-timedelta(days=2))}\n"
            f"Неделя  {stamp(day-timedelta(days=7))} – {stamp(day-timedelta(days=1))}\n"
            f"Сравним с {stamp(day-timedelta(days=14))} – {stamp(day-timedelta(days=8))}.")
    if day - timedelta(days=14) < FIRST - timedelta(days=1):
        text += "\nВ начале истории ещё недостаточно данных для сравнения двух недель."
    return text, keyboard([key("День", "day:"+d), key("Неделя", "week:"+d)],
                          [key("Другая дата", "calendar")])


def compare(r, period):
    from .bot_report import METRICS, number, interval
    pair = r["comparisons"][period]
    prev, cur = pair["previous"], pair["current"]
    lines = ["<b>Было → стало</b>", interval(prev) + " → " + interval(cur), ""]
    for k, (label, unit, digits) in METRICS.items():
        values = []
        for part in (prev, cur):
            v = part["metrics"].get(k)
            values.append("нет данных" if v is None else number(v * (100 if unit == "%" else 1), digits) + unit)
        lines.append(label + "\n" + " → ".join(values))
    return "\n".join(lines)


def render(r, period):
    d = r["report_date"]
    return report_text(r, period), keyboard(
        [key("День", "day:"+d), key("Неделя", "week:"+d)],
        [key("📈 Было → стало", "compare-" + period + ":" + d)],
        [key("📊 Изменение выручки за неделю", "why:"+d)],
        [key("₽ Инфляция", "cpi:"+d), key("⚠️ События", "events:"+d)],
        [key("📅 Другая дата", "calendar"), key("Меню", "home")])


def action_text(text):
    text = text.strip()
    if not text:
        return "nothing"
    cmd = text.split()[0].split("@")[0].lower()
    commands = {"/start":"home", "/menu":"home", "/help":"help", "/date":"calendar", "/last":"last",
                "/alerts":"alerts", "/schedule":"schedule"}
    if cmd in commands:
        return commands[cmd]
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return "pick:" + str(datetime.strptime(text, pattern).date())
        except ValueError:
            pass
    return "bad"


def answer(action, chat, saved, send, edit):
    back = keyboard([key("Сохранённые даты", "saved"), key("Меню", "home")])
    if action == "nothing":
        return
    if action == "examples":
        return edit(*examples(saved))
    if action == "alerts":
        return edit(*alerts(saved))
    if action in ("schedule", "pause", "resume"):
        if saved is None and action != "schedule" and jobs.automatic():
            jobs.set_value("paused", "1" if action == "pause" else "0")
        return edit(*schedule(saved))
    if action in ("home", "help"):
        return edit(HELP, back) if action == "help" else edit(*menu(saved))
    if action in ("saved", "last"):
        days = sorted(saved if saved is not None else state.list_business_dates(), reverse=True)
        if not days:
            return edit("Отчётов пока нет. Открой календарь.", keyboard([key("Календарь", "calendar")]))
        if action == "last":
            return edit(*choose(date.fromisoformat(days[0])))
        options = [key(stamp(d), "pick:"+d) for d in days[:12]]
        return edit("<b>Последние сохранённые даты</b>", keyboard(
            *[options[i:i+2] for i in range(0,len(options),2)], [key("Календарь", "calendar"),key("Меню","home")]))
    if action == "months":
        return edit(*months(saved))
    if action == "calendar":
        month = max(saved)[:7] if saved else str(load_settings().replay_start)[:7]
        return edit(*month_view(month, saved))
    if action.startswith("month:"):
        try:
            view = month_view(action[6:], saved)
        except ValueError:
            return edit(*months(saved))
        return edit(*view)
    try:
        mode, value = action.split(":", 1)
        day = date.fromisoformat(value)
        if mode not in ("pick","day","week","why","events","cpi","compare-day","compare-week") or not FIRST <= day <= LAST:
            raise ValueError
    except ValueError:
        return edit("Введи дату отчёта от 07.01.2025 до 31.08.2026 в формате ДД.ММ.ГГГГ.", back)
    if saved is not None and str(day) not in saved:
        return edit("Этой даты нет в архиве. В режиме с базой доступны все даты учебной истории.", back)
    if mode == "pick":
        return edit(*choose(day))
    started = perf_counter()
    source = "архив"
    if saved is None:
        cached = state.get_business_report(day)
        source = "сохранённый отчёт" if cached and cached.get("source") == "live_postgresql" else "новый расчёт"
    if source == "новый расчёт":
        edit("Считаю отчёт на " + stamp(day) +
             ". Проверяю две недели и данные для сравнения с инфляцией. "
             "Первый расчёт может занять несколько минут. Повторно нажимать кнопку не нужно.", None)
    report = jobs.report_for(day, saved)
    if mode in ("day", "week"):
        text, keys = render(report, mode)
        ready = perf_counter()
        edit(text, keys)
        jobs.log.info("Показан отчёт по запросу %s, период %s, источник %s. Подготовка %.2f с, показ %.2f с",
                      day, mode, source, ready - started, perf_counter() - ready)
        jobs.notices(chat, report, send, saved)
        return
    if mode.startswith("compare-"):
        text = compare(report, mode.split("-")[1])
    elif mode == "why":
        text = factor_text(report)
    elif mode == "cpi":
        text = "<b>Платёж и инфляция</b>\n" + escape(report["inflation"]["message"])
    else:
        pieces = [quality_text(report)] + [event_text(e) for e in report.get("anomaly_events", [])]
        text = "\n\n".join(filter(None, pieces)) or "Значимых предупреждений за эти сутки нет."
        return edit(text, keyboard([key("День", "day:"+value), key("Неделя", "week:"+value)],
                                   [key("Все аномалии", "alerts"), key("Меню", "home")]))
    edit(text, keyboard([key("День", "day:"+value), key("Неделя", "week:"+value)], [key("Меню", "home")]))
