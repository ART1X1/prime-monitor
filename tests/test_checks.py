"""Проверки качества на маленьких наборах, без учебной базы."""

import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from prime.checks import (
    DAILY_SQL,
    JOINED_REVENUE_SQL,
    SESSIONS_SQL,
    SOURCE_REVENUE_SQL,
    Payment,
    assess,
)


def _at(day: str, hour: int, minute: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00").astimezone(
        timezone.utc
    )


def _payment(
    payment_id: str,
    hour: int,
    amount: str = "100.00",
    status: str = "success",
    subscription_id: str = "sub",
    day: str = "2026-06-10",
) -> Payment:
    return Payment(
        payment_id=payment_id,
        subscription_id=subscription_id,
        paid_at=_at(day, hour),
        amount=Decimal(amount),
        status=status,
    )


def _full_day(day: str) -> list[Payment]:
    return [
        _payment(f"{day}-{hour}", hour, day=day, subscription_id=f"s{hour}")
        for hour in (0, 6, 12, 18)
    ]


def _usual_reference():
    from prime.checks import DayStat

    return [
        DayStat(day=date(2026, 5, 1), payments=4, hours=4, min_hour=0, max_hour=18)
        for _ in range(4)
    ]


def _report(payments: list[Payment], days: list[date], **kwargs):
    defaults = {
        "reference": _usual_reference(),
        "invalid_sessions": 0,
        "valid_sessions": 10,
        "source_revenue": Decimal("0.00"),
        "joined_revenue": Decimal("0.00"),
    }
    defaults.update(kwargs)
    return assess(days, payments, **defaults)


def _by_code(report):
    return {item.code: item for item in report.checks}


class CheckRulesTest(unittest.TestCase):
    def test_sql_uses_parameters_and_not_between(self) -> None:
        for statement in (DAILY_SQL, SESSIONS_SQL, SOURCE_REVENUE_SQL, JOINED_REVENUE_SQL):
            sql = statement.text.lower()
            self.assertIn(":period_start", sql)
            self.assertIn(":period_end", sql)
            self.assertNotIn("between", sql)
            self.assertNotIn("select *", sql)

    def test_exact_duplicate_is_counted_once(self) -> None:
        payments = _full_day("2026-06-10")
        payments.append(payments[0])
        report = _report(
            payments,
            [date(2026, 6, 10)],
            source_revenue=Decimal("400.00"),
            joined_revenue=Decimal("400.00"),
        )
        checks = _by_code(report)
        self.assertFalse(checks["exact_duplicates"].passed)
        self.assertIn("один раз", checks["exact_duplicates"].detail)
        self.assertFalse(checks["payment_id_unique"].passed)
        self.assertEqual(report.revenue_by_day[date(2026, 6, 10)], Decimal("400.00"))

    def test_conflicting_id_is_not_merged(self) -> None:
        report = _report(
            [
                _payment("p1", 12, amount="199.00"),
                _payment("p1", 12, amount="399.00"),
                *_full_day("2026-06-10")[1:],
            ],
            [date(2026, 6, 10)],
        )
        checks = _by_code(report)
        self.assertFalse(checks["conflicting_records"].passed)
        self.assertIn("Не выбирать", checks["conflicting_records"].on_error)
        revenue = report.revenue_by_day[date(2026, 6, 10)]
        self.assertNotEqual(revenue, Decimal("598.00"))
        self.assertNotEqual(revenue, Decimal("199.00"))
        self.assertEqual(revenue, Decimal("300.00"))

    def test_similar_charges_stay_separate(self) -> None:
        payments = _full_day("2026-06-10")
        payments.extend(
            [
                _payment("p1", 12, amount="199.00", subscription_id="same"),
                _payment("p2", 13, amount="199.00", subscription_id="same"),
            ]
        )
        report = _report(
            payments,
            [date(2026, 6, 10)],
            source_revenue=Decimal("798.00"),
            joined_revenue=Decimal("798.00"),
        )
        checks = _by_code(report)
        self.assertFalse(checks["similar_charges"].passed)
        self.assertIn("Не склеивать", checks["similar_charges"].on_error)
        self.assertEqual(report.revenue_by_day[date(2026, 6, 10)], Decimal("798.00"))

    def test_missing_calendar_day_is_not_zero_revenue(self) -> None:
        day = date(2026, 4, 14)
        report = _report([], [day], valid_sessions=0)
        checks = _by_code(report)
        self.assertFalse(checks["calendar_gap"].passed)
        self.assertIn("groupby", checks["calendar_gap"].detail)
        self.assertIsNone(report.revenue_by_day[day])
        self.assertTrue(checks["revenue_unavailable"].passed)
        self.assertIn("не ноль", checks["revenue_unavailable"].detail)

    def test_incomplete_day_revenue_is_unavailable(self) -> None:
        report = _report(
            [_payment("only", 3, amount="100.00")],
            [date(2026, 6, 10)],
        )
        checks = _by_code(report)
        self.assertFalse(checks["day_completeness"].passed)
        self.assertNotIn("5000", checks["day_completeness"].checks)
        self.assertIsNone(report.revenue_by_day[date(2026, 6, 10)])
        self.assertTrue(checks["revenue_unavailable"].passed)

    def test_complete_day_with_only_failed_payments_is_real_zero(self) -> None:
        payments = [_payment(f"p{hour}", hour, status="failed") for hour in (0, 6, 12, 18)]
        report = _report(payments, [date(2026, 6, 10)])
        self.assertEqual(report.revenue_by_day[date(2026, 6, 10)], Decimal("0.00"))
        self.assertTrue(_by_code(report)["revenue_unavailable"].passed)

    def test_bad_amount_and_unknown_status_are_excluded(self) -> None:
        payments = _full_day("2026-06-10")
        payments.append(_payment("zero", 9, amount="0.00"))
        payments.append(_payment("weird", 10, status="unknown"))
        report = _report(payments, [date(2026, 6, 10)])
        checks = _by_code(report)
        self.assertFalse(checks["amount_and_status"].passed)
        self.assertEqual(report.revenue_by_day[date(2026, 6, 10)], Decimal("400.00"))

    def test_session_ending_before_start_fails(self) -> None:
        report = _report(
            _full_day("2026-06-10"),
            [date(2026, 6, 10)],
            invalid_sessions=3,
        )
        checks = _by_code(report)
        self.assertFalse(checks["session_order"].passed)
        self.assertIn("Не учитывать", checks["session_order"].on_error)

    def test_joined_revenue_must_match_source(self) -> None:
        report = _report(
            _full_day("2026-06-10"),
            [date(2026, 6, 10)],
            source_revenue=Decimal("400.00"),
            joined_revenue=Decimal("800.00"),
        )
        checks = _by_code(report)
        self.assertFalse(checks["revenue_matches_source"].passed)
        self.assertIn("Не публиковать", checks["revenue_matches_source"].on_error)

    def test_ordinary_day_passes(self) -> None:
        report = _report(
            _full_day("2026-06-10"),
            [date(2026, 6, 10)],
            source_revenue=Decimal("400.00"),
            joined_revenue=Decimal("400.00"),
        )
        failed = [item.code for item in report.checks if not item.passed]
        self.assertEqual(failed, [])
        self.assertEqual(report.revenue_by_day[date(2026, 6, 10)], Decimal("400.00"))


if __name__ == "__main__":
    unittest.main()
