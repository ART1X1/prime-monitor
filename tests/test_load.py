"""Локальная замена периода не требует учебной базы."""

import sqlite3
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from prime.load import (
    PAYMENTS_SQL,
    SESSIONS_SQL,
    SUBSCRIPTIONS_SQL,
    period_bounds,
    store_period,
)


def _moment(day: str, hour: int = 0, minute: int = 0, second: int = 0) -> str:
    value = datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:{second:02d}+00:00")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


class SqlContractTest(unittest.TestCase):
    def test_queries_are_parameterized_and_half_open(self) -> None:
        for statement in (PAYMENTS_SQL, SUBSCRIPTIONS_SQL, SESSIONS_SQL):
            sql = statement.text.lower()
            self.assertIn(":period_start", sql)
            self.assertIn(":period_end", sql)
            self.assertNotIn("between", sql)
            self.assertNotIn("{", statement.text)
            self.assertNotIn("select *", sql)

    def test_period_bounds_are_utc_midnights(self) -> None:
        start, end = period_bounds(date(2026, 8, 23), date(2026, 8, 24))
        self.assertEqual(start, datetime(2026, 8, 23, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 8, 24, tzinfo=timezone.utc))

    def test_empty_period_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            period_bounds(date(2026, 8, 23), date(2026, 8, 23))


class StorePeriodTest(unittest.TestCase):
    def test_reload_replaces_the_day_and_keeps_the_neighbour(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "prime.sqlite"
            start = datetime(2026, 8, 23, tzinfo=timezone.utc)
            end = datetime(2026, 8, 24, tzinfo=timezone.utc)
            next_end = datetime(2026, 8, 25, tzinfo=timezone.utc)

            store_period(
                path,
                start,
                end,
                [
                    ("p1", "s1", _moment("2026-08-23", 12), "199.00", "success"),
                ],
                [
                    ("s1", _moment("2026-08-01"), None, "organic"),
                ],
                [("2026-08-23", 4)],
            )
            store_period(
                path,
                end,
                next_end,
                [
                    ("p2", "s2", _moment("2026-08-24", 9), "399.00", "failed"),
                ],
                [
                    ("s2", _moment("2026-08-24", 1), None, "crm"),
                ],
                [("2026-08-24", 1)],
            )
            store_period(
                path,
                start,
                end,
                [
                    ("p1", "s1", _moment("2026-08-23", 12), "250.50", "success"),
                ],
                [
                    ("s1", _moment("2026-08-01"), _moment("2026-08-23", 18), "organic"),
                ],
                [("2026-08-23", 0)],
            )

            connection = sqlite3.connect(path)
            payments = connection.execute(
                "select payment_id, amount, status from payments order by payment_id"
            ).fetchall()
            sessions = connection.execute(
                "select day, valid_sessions from sessions order by day"
            ).fetchall()
            subscription = connection.execute(
                "select subscription_id, ended_at, channel from subscriptions where subscription_id = 's1'"
            ).fetchone()
            duplicate_payments = connection.execute(
                """
                select payment_id
                from payments
                group by payment_id
                having count(*) > 1
                """
            ).fetchall()
            connection.close()

        self.assertEqual(
            payments,
            [("p1", "250.50", "success"), ("p2", "399.00", "failed")],
        )
        self.assertEqual(sessions, [("2026-08-23", 0), ("2026-08-24", 1)])
        self.assertEqual(subscription[0], "s1")
        self.assertEqual(subscription[2], "organic")
        self.assertIsNotNone(subscription[1])
        self.assertEqual(duplicate_payments, [])

    def test_subscription_outside_the_period_stays(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "prime.sqlite"
            start = datetime(2026, 8, 23, tzinfo=timezone.utc)
            end = datetime(2026, 8, 24, tzinfo=timezone.utc)
            store_period(
                path,
                datetime(2026, 8, 1, tzinfo=timezone.utc),
                datetime(2026, 8, 2, tzinfo=timezone.utc),
                [],
                [
                    (
                        "gone",
                        _moment("2026-07-01"),
                        _moment("2026-08-22", 23, 59, 59),
                        "social",
                    )
                ],
                [("2026-08-01", 2)],
            )
            store_period(path, start, end, [], [], [("2026-08-23", 3)])

            connection = sqlite3.connect(path)
            kept = connection.execute(
                "select channel from subscriptions where subscription_id = 'gone'"
            ).fetchone()
            connection.close()

        self.assertEqual(kept, ("social",))

    def test_failed_write_rolls_back_the_whole_day(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "prime.sqlite"
            start = datetime(2026, 8, 23, tzinfo=timezone.utc)
            end = datetime(2026, 8, 24, tzinfo=timezone.utc)
            store_period(
                path,
                start,
                end,
                [("p1", "s1", _moment("2026-08-23", 8), "199.00", "success")],
                [],
                [("2026-08-23", 5)],
            )
            with self.assertRaises(sqlite3.IntegrityError):
                store_period(
                    path,
                    start,
                    end,
                    [
                        ("p1", "s1", _moment("2026-08-23", 8), "10.00", "success"),
                        ("p1", "s1", _moment("2026-08-23", 9), "11.00", "failed"),
                    ],
                    [],
                    [("2026-08-23", 1)],
                )

            connection = sqlite3.connect(path)
            payments = connection.execute(
                "select payment_id, amount from payments"
            ).fetchall()
            sessions = connection.execute(
                "select valid_sessions from sessions"
            ).fetchall()
            connection.close()

        self.assertEqual(payments, [("p1", "199.00")])
        self.assertEqual(sessions, [(5,)])


if __name__ == "__main__":
    unittest.main()
