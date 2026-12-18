"""Метрики подписки ПРАЙМ."""


def revenue(payments):
    """Сумма списаний."""
    return sum(payment["amount"] for payment in payments)


def revenue_for_period(days):
    """Выручка за период в рублях."""
    amounts = [day.get("revenue_minor") for day in days]

    if not amounts or None in amounts:
        return None

    return sum(amounts) / 100


def average_active_base(days):
    """Среднее число активных подписок на конец дня."""
    subscriptions = [day.get("active_end") for day in days]

    if not subscriptions or None in subscriptions:
        return None

    return sum(subscriptions) / len(subscriptions)
