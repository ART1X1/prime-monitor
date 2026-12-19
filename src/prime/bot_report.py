"""Текст сводки, объяснения и отдельные предупреждения для Telegram."""
from datetime import date
from html import escape

METRICS = {
    "revenue": ("Выручка", " ₽", 2),
    "average_active": ("Активная база", "", 1),
    "average_payment": ("Средний платёж", " ₽", 2),
    "payment_frequency": ("Платежи на подписку", "", 4),
    "decline_rate": ("Отказы", "%", 2),
    "refund_rate": ("Возвраты", "%", 2),
    "churn_rate": ("Отток", "%", 2),
    "sessions_per_100": ("Сессии на 100 подписок в сутки", "", 2),
}
HELP = """<b>Как читать отчёт</b>
Дата сверху — утро отчёта. День заканчивается в полночь по UTC. Например, на утро 24 августа сравниваем 23 и 22 августа. За неделю сравниваем 17–23 и 10–16 августа.

<b>Выручка</b> — сумма успешных платежей.
<b>Активная база</b> — среднее число активных подписок на конец суток.
<b>Средний платёж</b> — выручка на успешный платёж.
<b>Платежи на подписку</b> — число успешных платежей на среднюю базу.
<b>Отказы</b> — доля отказов среди всех попыток оплаты.
<b>Возвраты</b> — доля возвратов среди списаний, включая возвращённые.
<b>Отток</b> — доля подписок из начальной базы, завершившихся за период.
<b>Сессии</b> — корректные сессии × 100 / сумма дневных остатков базы.

У долей изменение указано в процентных пунктах. У остальных показателей — в процентах. Если данных недостаточно, число не публикуется."""


def number(x, digits=2, sign=False):
    x = float(x)
    text = f"{abs(x):,.{digits}f}".replace(",", " ").replace(".", ",")
    if round(abs(x), digits) == 0:
        return text
    return ("−" if x < 0 else "+" if sign else "") + text


def stamp(iso):
    return date.fromisoformat(str(iso)).strftime("%d.%m.%Y")


def interval(part):
    a, b = stamp(part["period_start"]), stamp(part["period_end"])
    return b if a == b else f"{a} – {b}"


def metric_line(key, value, previous):
    name, unit, digits = METRICS[key]
    if value is None:
        return name + " · нет данных"
    rate = unit == "%"
    if key == "average_active" and float(value).is_integer():
        digits = 0
    amount = number(value * (100 if rate else 1), digits) + unit
    delta = "нет сравнения"
    if previous is not None:
        if rate:
            delta = number((value - previous) * 100, 2, True) + " п. п."
        elif previous:
            delta = number((value / previous - 1) * 100, 2, True) + "%"
        elif value == 0:
            delta = "без изменений"
        else:
            delta = "было 0"
    return f"{name} · <b>{amount}</b>  {delta}"


def factor_text(report):
    f = report["factor_analysis"]
    header = "<b>Изменение выручки за неделю</b>"
    if f["status"] != "ok":
        return header + "\n" + escape(f.get("reason") or "Нет двух полных недель.")
    effects = {"База": f["base_effect"], "Частота": f["frequency_effect"], "Средний платёж": f["price_effect"]}
    lines = [header, f'{stamp(f["current_start"])} – {stamp(f["current_end"])}',
             f'Сравнение с {stamp(f["previous_start"])} – {stamp(f["previous_end"])}',
             f'{number(f["previous_revenue"])} → {number(f["current_revenue"])} ₽']
    for label, amount in effects.items():
        lines.append(f"{label}  {number(amount, 2, True)} ₽")
    lines.append(f'<b>Итого  {number(f["total_change"], 2, True)} ₽</b>')
    main = max(effects, key=lambda k: abs(float(effects[k])))
    if not float(f["total_change"]):
        lines.append("Вклады компенсировали друг друга." if float(effects[main]) else "Выручка не изменилась.")
    else:
        lines.append("Наибольший вклад — " + main.lower() + ".")
    return "\n".join(lines)


def quality_scope(report, dates):
    week = report.get("comparisons", {}).get("week", {})
    labels = []
    for side, label in (("previous", "Предыдущая неделя"), ("current", "Текущая неделя")):
        part = week.get(side)
        if part and any(part["period_start"] <= d <= part["period_end"] for d in dates):
            labels.append(label + "  ·  " + interval(part))
    return labels


def quality_text(r, checks=None):
    problems = {}
    if checks is None:
        checks = r.get("quality_checks", [])
    for c in checks:
        if not c["passed"] and c["code"] not in ("similar_charges", "session_order"):
            problems.setdefault(c["date"], set()).add(c["code"])
    if not problems:
        return ""
    title = "⚠️ <b>Качество данных</b>"
    if r.get("report_date"):
        title += "  ·  отчёт на " + stamp(r["report_date"])
    lines = [title] + quality_scope(r, problems) + [""]
    for day, codes in sorted(problems.items()):
        reasons = []
        if "calendar_gap" in codes:
            reasons.append("нет платежей")
        elif "day_completeness" in codes:
            reasons.append("неполная выгрузка платежей")
        if "sessions_present" in codes:
            reasons.append("нет корректных сессий")
        if "subscriptions_complete" in codes:
            reasons.append("проверьте подписки")
        if not reasons:
            reasons.append("не пройдены проверки платежей")
        lines.append(stamp(day) + " · " + ", ".join(reasons))
    week = r.get("comparisons", {}).get("week")
    if week and any(p["metrics"].get("revenue") is None for p in week.values()):
        if week["current"]["metrics"].get("revenue") is not None:
            lines.append("\nВыручка за " + interval(week["current"]) + " рассчитана.")
        lines.append("Сравнение недельной выручки и разбор по факторам недоступны.")
    lines.append("Проверьте загрузку за эти сутки. Пропуски не означают падение до нуля.")
    return "\n".join(lines)


def event_text(event):
    return "🚨 <b>Аномалия за " + stamp(event["data_date"]) + "</b>\n" + escape(event["detail"])[:3000]


def report_text(r, period="day"):
    periods = r["comparisons"][period]
    prev, cur = periods["previous"], periods["current"]
    name = "День" if period == "day" else "Неделя"
    lines = [f'<b>ПРАЙМ  ·  {name}  ·  {stamp(r["report_date"])}</b>',
             interval(cur) + "  /  сравнение с " + interval(prev), ""]
    for key in METRICS:
        if key == "revenue":
            lines.append("<b>💳 Оплаты и база</b>")
        if key == "decline_rate":
            lines.append("\n<b>📍 Отказы, возвраты и активность</b>")
        lines.append(metric_line(key, cur["metrics"].get(key), prev["metrics"].get(key)))
    if period == "week":
        lines.extend(["", factor_text(r)])
    else:
        f = r.get("factor_analysis", {})
        if f.get("status") == "ok":
            lines.append("\nВыручка за 7 дней  " + number(f["total_change"], 2, True) + " ₽ к предыдущей неделе.")
    issues = {c["date"] for c in r.get("quality_checks", [])
              if not c["passed"] and c["code"] not in ("similar_charges", "session_order")}
    if issues:
        scopes = quality_scope(r, issues)
        if scopes:
            lines.append("\n⚠️ Неполные данные. " + "\n".join(scopes))
        else:
            lines.append("\n⚠️ Есть ограничения качества данных.")
        if period == "day" and not issues.intersection({prev["period_start"], cur["period_start"]}):
            lines.append("Эти даты не входят в дневное сравнение.")
        lines.append("Подробности в разделе «События».")
    if r.get("anomaly_events"):
        lines.append("За последние сутки обнаружена аномалия. Подробности в разделе «События».")
    elif r.get("anomaly_status") == "quality_failed":
        lines.append("За последние сутки недостаточно данных для проверки аномалий.")
    inf = r.get("inflation", {})
    if inf.get("status") == "ok":
        lines.append(f'\nИнфляция за {inf["month"][5:]}.{inf["month"][:4]}  {number(inf["inflation_pct"])}% г/г.'
                     f' Реальный рост платежа  {number(inf["real_growth_pct"], 2, True)}%.')
    else:
        lines.append("\n" + escape(inf.get("message", "Нет данных об инфляции.")))
    return "\n".join(lines)
