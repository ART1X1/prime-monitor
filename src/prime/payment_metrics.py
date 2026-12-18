"""Показатели оплат за день или неделю."""

from .metrics import average_active_base


def average_payment(days):
    """Средняя сумма успешного платежа в рублях."""
    total_kopecks = 0
    total_successful = 0

    for day in days:
        revenue = day.get("revenue_minor")
        successful = day.get("successful")
        if revenue is None or successful is None:
            return None
        if revenue < 0 or successful < 0:
            return None

        total_kopecks += revenue
        total_successful += successful

    if total_successful == 0:
        return None

    return total_kopecks / 100 / total_successful


def unsuccessful_share(attempts, successful):
    """Доля попыток без итогового success, включая отказы и возвраты."""
    if attempts is None or successful is None:
        return None
    if attempts <= 0 or successful < 0 or successful > attempts:
        return None
    return (attempts - successful) / attempts


def failure_rate(days):
    """Общая доля отказов и возвратов для прежней сводки."""
    total_attempts = 0
    total_successful = 0

    for day in days:
        attempts = day.get("attempts")
        successful = day.get("successful")
        if attempts == 0 and successful == 0:
            continue
        if unsuccessful_share(attempts, successful) is None:
            return None
        total_attempts += attempts
        total_successful += successful

    return unsuccessful_share(total_attempts, total_successful)


def _payment_counts(days):
    """Суммируем попытки и три итоговых статуса за весь период."""
    if not days:
        return None

    totals = {"attempts": 0, "successful": 0, "failed": 0, "refunded": 0}
    for day in days:
        if not isinstance(day, dict) or day.get("payments_ok", True) is not True:
            return None

        for key in totals:
            value = day.get(key)
            if type(value) is not int or value < 0:
                return None
            totals[key] += value

        if day["attempts"] == 0:
            return None
        if day["successful"] + day["failed"] + day["refunded"] != day["attempts"]:
            return None

    if totals["attempts"] == 0:
        return None
    return totals


def decline_rate(days):
    """Доля отказов среди всех попыток списания."""
    counts = _payment_counts(days)
    if counts is None:
        return None
    return counts["failed"] / counts["attempts"]


def refund_rate(days):
    """Доля возвратов среди платежей, по которым деньги списали."""
    counts = _payment_counts(days)
    if counts is None:
        return None

    charged = counts["successful"] + counts["refunded"]
    if charged == 0:
        return None
    return counts["refunded"] / charged


def payments_per_subscription(days):
    """Число успешных платежей за период на одну активную подписку."""
    total_successful = 0

    for day in days:
        successful = day.get("successful")
        active = day.get("active_end")
        if successful is None or active is None:
            return None
        if successful < 0 or active < 0:
            return None

        total_successful += successful

    average_base = average_active_base(days)
    if average_base is None or average_base == 0:
        return None

    return total_successful / average_base
