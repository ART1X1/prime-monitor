"""Правила аномалий без учебной базы и без особых дат."""

import unittest
from datetime import date
from decimal import Decimal

from prime.anomalies import (
    CANCELLATIONS_SQL,
    PAYMENTS_SQL,
    DayFacts,
    MemoryStore,
    comparable_days,
    evaluate,
)


def _facts(
    cancellations: int = 100,
    payments: int | None = 100,
    unsuccessful: int | None = 5,
    revenue: str | None = "1000.00",
) -> DayFacts:
    return DayFacts(
        cancellations=cancellations,
        payments=payments,
        unsuccessful=unsuccessful,
        revenue=None if revenue is None else Decimal(revenue),
    )


def _usual() -> list[DayFacts]:
    return [_facts() for _ in range(4)]


class AnomalyRulesTest(unittest.TestCase):
    def test_sql_is_parameterized(self) -> None:
        for statement in (PAYMENTS_SQL, CANCELLATIONS_SQL):
            sql = statement.text.lower()
            self.assertIn(":period_start", sql)
            self.assertIn(":period_end", sql)
            self.assertNotIn("between", sql)
            self.assertNotIn("select *", sql)

    def test_comparable_days_are_the_same_weekday(self) -> None:
        days = comparable_days(date(2026, 6, 10))
        self.assertEqual(len(days), 4)
        self.assertTrue(all(day.weekday() == date(2026, 6, 10).weekday() for day in days))
        self.assertEqual(days[0], date(2026, 6, 3))

    def test_three_times_the_usual_weekday_is_a_spike(self) -> None:
        day = date(2026, 6, 10)
        store = MemoryStore()
        quiet = evaluate(day, _facts(cancellations=200), _usual(), True, store)
        self.assertEqual(quiet, [])
        loud = evaluate(day, _facts(cancellations=400), _usual(), True, store)
        self.assertEqual(len(loud), 1)
        self.assertIn("отмены подписок", loud[0])
        self.assertIn("400", loud[0])

    def test_open_incident_is_not_repeated(self) -> None:
        first = date(2026, 6, 10)
        second = date(2026, 6, 11)
        store = MemoryStore()
        self.assertEqual(
            len(evaluate(first, _facts(cancellations=400), _usual(), True, store)),
            1,
        )
        self.assertEqual(
            evaluate(second, _facts(cancellations=500), _usual(), True, store),
            [],
        )
        self.assertTrue(store.get("cancellations", second).fired)
        self.assertFalse(store.get("cancellations", second).warned)

    def test_new_event_warns_once_after_the_previous_closed(self) -> None:
        store = MemoryStore()
        first = date(2026, 6, 10)
        quiet = date(2026, 6, 11)
        again_day = date(2026, 6, 12)
        evaluate(first, _facts(cancellations=400), _usual(), True, store)
        evaluate(quiet, _facts(cancellations=100), _usual(), True, store)
        again = evaluate(again_day, _facts(cancellations=400), _usual(), True, store)
        self.assertEqual(len(again), 1)
        self.assertIn("отмены подписок", again[0])

    def test_same_anomaly_after_an_earlier_day_is_not_repeated(self) -> None:
        store = MemoryStore()
        anomaly = date(2026, 6, 10)
        earlier = date(2026, 6, 3)
        first = evaluate(anomaly, _facts(cancellations=400), _usual(), True, store)
        evaluate(earlier, _facts(cancellations=100), _usual(), True, store)
        second = evaluate(anomaly, _facts(cancellations=400), _usual(), True, store)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_bad_quality_day_does_not_run_rules(self) -> None:
        store = MemoryStore()
        store.save("revenue", date(2026, 6, 3), True, True)
        warnings = evaluate(
            date(2026, 6, 10),
            _facts(cancellations=900, revenue="1.00", unsuccessful=80),
            _usual(),
            False,
            store,
        )
        self.assertEqual(warnings, [])
        self.assertTrue(store.get("revenue", date(2026, 6, 3)).warned)

    def test_revenue_drop_and_failed_share_use_the_same_ratio(self) -> None:
        day = date(2026, 6, 10)
        store = MemoryStore()
        mild = evaluate(day, _facts(revenue="400.00", unsuccessful=10), _usual(), True, store)
        self.assertEqual(mild, [])
        sharp = evaluate(day, _facts(revenue="300.00", unsuccessful=20), _usual(), True, store)
        self.assertEqual(len(sharp), 2)
        self.assertIn("выручка", sharp[0])
        self.assertIn("доля неуспешных оплат", sharp[1])

    def test_missing_baseline_does_not_invent_a_fixed_threshold(self) -> None:
        short = [_facts(), _facts()]
        warnings = evaluate(
            date(2026, 6, 10),
            _facts(cancellations=10000, revenue="1.00", unsuccessful=90),
            short,
            True,
            MemoryStore(),
        )
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
