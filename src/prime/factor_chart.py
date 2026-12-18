"""Каскадная диаграмма вкладов в изменение выручки."""

from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter


def build_waterfall(result):
    if result["status"] != "ok":
        raise ValueError("Факторный анализ недоступен")

    effects = [float(result[key]) for key in ("base_effect", "frequency_effect", "price_effect")]
    total = float(result["total_change"])
    names = ["Активная\nбаза", "Частота\nплатежей", "Средний\nплатёж", "Изменение\nвыручки"]

    # Ось показывает изменение относительно предыдущей выручки, а не её абсолютный уровень.
    levels = [0.0]
    for effect in effects:
        levels.append(levels[-1] + effect)

    fig = Figure(figsize=(9, 4.3), layout="constrained")
    ax = fig.subplots()
    width = 0.62
    for i, effect in enumerate(effects):
        before, after = levels[i], levels[i + 1]
        color = "#28734b" if effect >= 0 else "#b04444"
        ax.bar(i, abs(effect), bottom=min(before, after), width=width, color=color, zorder=3)
        ax.plot([i + width / 2, i + 1 - width / 2], [after, after],
                color="#787878", linestyle="--", linewidth=1)
    ax.bar(3, abs(total), bottom=min(0, total), width=width, color="#414954", zorder=3)

    all_levels = levels + [total]
    span = max(max(all_levels) - min(all_levels), 1.0)
    ax.set_ylim(min(all_levels) - .24 * span, max(all_levels) + .24 * span)
    for i, value in enumerate(effects + [total]):
        end = levels[i + 1] if i < 3 else total
        label = f"{value:+,.2f}".replace(",", " ").replace(".", ",")
        ax.annotate(label, (i, end), xytext=(0, 7 if value >= 0 else -7),
                    textcoords="offset points", ha="center",
                    va="bottom" if value >= 0 else "top", fontsize=10, fontweight="medium")
    ax.axhline(0, color="#6e6e6e", linewidth=0.8)
    ax.set_xticks(range(4), names)
    ax.set_ylabel("Изменение выручки, ₽")
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}".replace(",", " ")))
    ax.grid(axis="y", alpha=.18, zorder=0)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.tick_params(axis="both", length=0)
    return fig
