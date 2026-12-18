import unittest
from datetime import date

from prime.report_periods import get_report_periods


class TestReportPeriods(unittest.TestCase):
    def test_day(self):
        self.assertEqual(get_report_periods(date(2026, 8, 24), 'day'), (date(2026, 8, 23), date(2026, 8, 23), date(2026, 8, 22), date(2026, 8, 22)))

    def test_week(self):
        self.assertEqual(get_report_periods(date(2026, 8, 24), 'week'), (date(2026, 8, 17), date(2026, 8, 23), date(2026, 8, 10), date(2026, 8, 16)))

    def test_week_midweek(self):
        self.assertEqual(get_report_periods(date(2026, 8, 26), 'week'), (date(2026, 8, 19), date(2026, 8, 25), date(2026, 8, 12), date(2026, 8, 18)))

    def test_month_boundary(self):
        self.assertEqual(get_report_periods('2026-09-01', 'day'), (date(2026, 8, 31), date(2026, 8, 31), date(2026, 8, 30), date(2026, 8, 30)))

    def test_year_boundary(self):
        self.assertEqual(get_report_periods('2026-01-01', 'week'), (date(2025, 12, 25), date(2025, 12, 31), date(2025, 12, 18), date(2025, 12, 24)))

    def test_leap_year(self):
        self.assertEqual(get_report_periods('2024-03-01', 'day'), (date(2024, 2, 29), date(2024, 2, 29), date(2024, 2, 28), date(2024, 2, 28)))

    def test_invalid_period(self):
        with self.assertRaises(ValueError):
            get_report_periods('2026-08-24', 'month')

    def test_invalid_date(self):
        with self.assertRaises(ValueError):
            get_report_periods('2026-02-30', 'day')


if __name__ == '__main__':
    unittest.main()
