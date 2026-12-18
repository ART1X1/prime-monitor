import json
import os
import subprocess
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
from contextlib import redirect_stdout
from io import StringIO

from prime import project_cli as cli
from prime import project_state as state
from prime.business_report import build_business_report
from prime.metrics import average_active_base, revenue_for_period
from prime.payment_metrics import payments_per_subscription
from prime.service_usage import sessions_per_100, load_service_usage

DAY = date(2026, 6, 8)
FIXTURE = Path(__file__).parent / "fixtures" / "business_example.json"


def sample():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["days"]


class TestBusinessReport(unittest.TestCase):
    def calculate(self, rows=None, inflation=None):
        return build_business_report(DAY, sample() if rows is None else rows, inflation)

    def test_week_aggregates_and_factor(self):
        report = self.calculate()
        week = report["comparisons"]["week"]
        current, previous = week["current"]["metrics"], week["previous"]["metrics"]
        self.assertEqual(previous["revenue"], 45000)
        self.assertEqual(current["revenue"], 42000)
        self.assertEqual(current["average_active"], 1000)
        self.assertAlmostEqual(current["payment_frequency"], 0.14)
        self.assertEqual(current["average_payment"], 300)
        self.assertAlmostEqual(current["decline_rate"], 0.10)
        self.assertAlmostEqual(current["refund_rate"], 4 / 144)
        self.assertIsNone(current["churn_rate"])
        self.assertIsNone(current["sessions_per_100"])
        factor = report["factor_analysis"]
        self.assertEqual(factor["status"], "ok")
        self.assertEqual(factor["base_effect"], "0.00")
        self.assertEqual(factor["frequency_effect"], "-3000.00")
        self.assertEqual(factor["price_effect"], "0.00")
        self.assertEqual(sum(Decimal(factor[k]) for k in ("base_effect", "frequency_effect", "price_effect")), Decimal(factor["total_change"]))

    def test_rolling_daily_and_weekly_windows(self):
        report = build_business_report("2026-06-06", sample())
        week = report["comparisons"]["week"]
        self.assertEqual(week["current"]["period_start"], "2026-05-30")
        self.assertEqual(week["current"]["period_end"], "2026-06-05")
        self.assertEqual(report["comparisons"]["day"]["current"]["period_start"], "2026-06-05")
        self.assertEqual(report["factor_analysis"]["current_start"], week["current"]["period_start"])

    def test_missing_day_and_duplicate(self):
        for rows in [sample()[1:], sample() + [sample()[0]]]:
            previous = self.calculate(rows)["comparisons"]["week"]["previous"]
            self.assertFalse(previous["quality"]["payments_ok"])
            self.assertIsNone(previous["metrics"]["revenue"])
            self.assertIsNone(previous["metrics"]["average_active"])
        self.assertEqual(self.calculate(sample()[1:])["factor_analysis"]["status"], "unavailable")

    def test_payment_and_subscription_quality_independent(self):
        rows = sample()
        rows[-1]["payments_ok"] = False
        metrics = self.calculate(rows)["comparisons"]["week"]["current"]["metrics"]
        self.assertIsNone(metrics["revenue"])
        self.assertEqual(metrics["average_active"], 1000)
        rows = sample()
        rows[-1].pop("subscriptions_ok")
        metrics = self.calculate(rows)["comparisons"]["week"]["current"]["metrics"]
        self.assertEqual(metrics["revenue"], 42000)
        self.assertIsNone(metrics["average_active"])
        self.assertIsNone(metrics["payment_frequency"])

    def test_payment_flag_must_be_explicit(self):
        rows = sample()
        del rows[-1]["payments_ok"]
        self.assertIsNone(self.calculate(rows)["comparisons"]["day"]["current"]["metrics"]["revenue"])

    def test_zero_success_and_real_attempts(self):
        rows = sample()
        rows[-1].update(successful=0, revenue_minor=0, failed=rows[-1]["attempts"], refunded=0)
        metrics = self.calculate(rows)["comparisons"]["day"]["current"]["metrics"]
        self.assertEqual(metrics["revenue"], 0)
        self.assertEqual(metrics["decline_rate"], 1)
        self.assertIsNone(metrics["refund_rate"])
        self.assertEqual(metrics["payment_frequency"], 0)
        self.assertIsNone(metrics["average_payment"])

    def test_zero_attempts_unavailable(self):
        rows = sample()
        rows[-1].update(attempts=0, successful=0, revenue_minor=0)
        self.assertIsNone(self.calculate(rows)["comparisons"]["day"]["current"]["metrics"]["revenue"])

    def test_wrong_types_and_invalid_counts(self):
        for field, value in [("attempts", 1), ("successful", -1), ("revenue_minor", 0),
                             ("successful", True), ("attempts", "25")]:
            rows = sample()
            rows[-1][field] = value
            self.assertIsNone(self.calculate(rows)["comparisons"]["day"]["current"]["metrics"]["revenue"])

    def test_future_dates_ignored(self):
        rows = sample()
        rows.append({**rows[-1], "date": DAY.isoformat(), "revenue_minor": 1000000000})
        self.assertEqual(self.calculate(rows), self.calculate())

    def test_inflation_yoy_and_as_of(self):
        rows = []
        for year, payment in [(2025, 10000), (2026, 11000)]:
            for i in range(31):
                rows.append({"date": date(year, 5, 1).replace(day=i + 1).isoformat(),
                             "attempts": 1, "successful": 1,
                             "revenue_minor": payment, "payments_ok": True})
        releases = [
            {"month": "2026-04", "published_at": "2026-05-12", "inflation_pct": 5},
            {"month": "2026-05", "published_at": "2026-06-07", "inflation_pct": 8},
            {"month": "2026-05", "published_at": "2026-06-08", "inflation_pct": 9},
        ]
        result = self.calculate(rows, releases)["inflation"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["payment_growth_pct"], 10)
        self.assertEqual(result["difference_pp"], 2)
        self.assertEqual(result["real_growth_pct"], 1.85)
        rows[0]["payments_ok"] = False
        self.assertEqual(self.calculate(rows, releases)["inflation"]["status"], "reference")

    def test_service_usage_loader_integration(self):
        rows = sample()
        for row in rows:
            row["sessions"] = 300
        def usage_loader(records):
            # Emulates the independently queried period output, not a database call.
            return {"sessions_per_100": sessions_per_100(300 * len(records), sum(r["active_end"] for r in records))}
        loader = Mock(side_effect=usage_loader)
        report = build_business_report(DAY, rows, usage_loader=loader)
        self.assertEqual(loader.call_count, 4)
        self.assertEqual(report["comparisons"]["week"]["current"]["metrics"]["sessions_per_100"], 30)
        self.assertNotIn("sessions_per_100", report["unavailable_metrics"])
        rows[-1]["sessions"] = 0
        report = build_business_report(DAY, rows, usage_loader=loader)
        self.assertIsNone(report["comparisons"]["week"]["current"]["metrics"]["sessions_per_100"])
        self.assertIsNone(report["comparisons"]["day"]["current"]["metrics"]["sessions_per_100"])

    def test_service_usage_guards(self):
        self.assertEqual(sessions_per_100(2100, 7000), 30)
        self.assertIsNone(sessions_per_100(2100, 0))
        self.assertIsNone(sessions_per_100(None, 100))
        self.assertIsNone(load_service_usage([])["sessions_per_100"])

    def test_churn_periods_and_cohort(self):
        loader = Mock(return_value={"active_start": 1000, "churned": 12, "churn_rate": 0.012})
        report = build_business_report(DAY, sample(), churn_loader=loader)
        self.assertEqual(
            [call.args for call in loader.call_args_list],
            [(date(2026, 6, 7), DAY), (date(2026, 6, 6), date(2026, 6, 7)),
             (date(2026, 6, 1), DAY), (date(2026, 5, 25), date(2026, 6, 1))],
        )
        self.assertNotIn("churn_rate", report["unavailable_metrics"])
        current = report["comparisons"]["week"]["current"]
        self.assertEqual(current["metrics"]["churn_rate"], 0.012)
        self.assertEqual(current["churn_details"], {"active_start": 1000, "churned": 12})
        self.assertIsNone(current["churn_reason"])

    def test_churn_quality_gate(self):
        rows = sample()
        rows[-1]["subscriptions_ok"] = False
        loader = Mock(return_value={"active_start": 1000, "churned": 10, "churn_rate": 0.01})
        report = build_business_report(DAY, rows, churn_loader=loader)
        self.assertEqual(loader.call_count, 2)
        self.assertIsNone(report["comparisons"]["week"]["current"]["metrics"]["churn_rate"])
        self.assertEqual(report["comparisons"]["week"]["previous"]["metrics"]["churn_rate"], 0.01)
        self.assertEqual(report["comparisons"]["week"]["current"]["metrics"]["revenue"], 42000)

    def test_churn_zero_and_invalid(self):
        cases = [
            ({"active_start": 1000, "churned": 0, "churn_rate": 0.0}, 0.0),
            ({"active_start": 0, "churned": 0, "churn_rate": None}, None),
            ({"active_start": 2, "churned": 3, "churn_rate": 1.5}, None),
            ({"active_start": 10, "churned": 1, "churn_rate": 0.2}, None),
            ({"active_start": 10, "churned": 1, "churn_rate": float("nan")}, None),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                report = build_business_report(DAY, sample(), churn_loader=Mock(return_value=data))
                current = report["comparisons"]["week"]["current"]
                self.assertEqual(current["metrics"]["churn_rate"], expected)
                self.assertEqual(current["churn_reason"] is None, expected is not None)

    def test_churn_offline_unavailable(self):
        report = self.calculate()
        self.assertIn("churn_rate", report["unavailable_metrics"])
        self.assertIsNone(report["comparisons"]["week"]["current"]["metrics"]["churn_rate"])

    def test_teammate_functions(self):
        records = sample()[-7:]
        self.assertEqual(average_active_base(records), 1000)
        self.assertEqual(revenue_for_period(records), 42000)
        self.assertEqual(payments_per_subscription(records), 0.14)


class TestBusinessStorage(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.sqlite"
        self.env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PRIME_STATE_DB": str(self.db),
                    "PRIME_LOG_PATH": str(Path(folder.name) / "test.log")}
        p = patch.object(state, "DB_PATH", self.db)
        p.start()
        self.addCleanup(p.stop)
        self.report = build_business_report(DAY, sample())

    def test_database_upsert(self):
        state.save_business_report(self.report)
        state.save_business_report(self.report)
        self.assertEqual(state.list_business_dates(), [DAY.isoformat()])
        self.assertEqual(state.get_business_report(DAY), self.report)
        self.assertEqual(state.get_factor_analysis(DAY), self.report["factor_analysis"])
        self.assertFalse(state.is_processed(DAY))

    def test_atomic_rollback(self):
        run_id = state.start_run("replay", DAY)
        self.report["bad"] = float("nan")
        with self.assertRaises(ValueError):
            state.complete_replay(run_id, DAY, business_result=self.report)
        self.assertIsNone(state.get_business_report(DAY))
        self.assertIsNone(state.get_factor_analysis(DAY))
        self.assertFalse(state.is_processed(DAY))
        self.assertEqual(state.recent_runs()[0]["status"], "running")

    def test_replay_future_loader_hook(self):
        with patch.object(cli, "process_date", return_value={"business_report": self.report}), redirect_stdout(StringIO()):
            self.assertEqual(cli.run_replay(DAY, DAY), DAY)
        self.assertTrue(state.is_processed(DAY))
        self.assertEqual(state.get_business_report(DAY), self.report)

    def test_cli_offline_does_not_mark_processed(self):
        result = subprocess.run(
            [sys.executable, "-m", "prime.project_cli", "analytics", "--date", DAY.isoformat(),
             "--input", str(FIXTURE), "--save"], env=self.env, capture_output=True,
            text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["source"], "offline_input")
        self.assertFalse(state.is_processed(DAY))
        self.assertEqual(state.get_business_report(DAY)["source"], "offline_input")


if __name__ == "__main__":
    unittest.main()
