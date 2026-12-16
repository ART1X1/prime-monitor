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


def failure_rate(days):
    """Доля неуспешных попыток оплаты от 0 до 1."""
    total_attempts = 0
    total_failed = 0

    for day in days:
        attempts = day.get("attempts")
        successful = day.get("successful")
        if attempts is None or successful is None:
            return None
        if successful < 0 or successful > attempts:
            return None

        total_attempts += attempts
        total_failed += attempts - successful

    if total_attempts == 0:
        return None

    return total_failed / total_attempts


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
