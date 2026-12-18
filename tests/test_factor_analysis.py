import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stdout
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from prime import project_cli as cli
from prime import project_state as state
from prime.factor_analysis import calculate_factor_analysis, get_factor_periods
from prime.factor_chart import build_waterfall


FIXTURE = Path(__file__).parent / "fixtures" / "factor_example.json"
REPORT_DATE = date(2026, 6, 8)


class TestFactorAnalysis(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def calculate(self):
        return calculate_factor_analysis(REPORT_DATE, **self.data)

    def assert_reconciled(self, result):
        effects = sum(Decimal(result[key]) for key in ("base_effect", "frequency_effect", "price_effect"))
        self.assertEqual(effects, Decimal(result["total_change"]))
        self.assertEqual(effects, Decimal(result["current_revenue"]) - Decimal(result["previous_revenue"]))

    def test_exact_contributions(self):
        result = self.calculate()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["base_effect"], "55000.00")
        self.assertEqual(result["frequency_effect"], "-27500.00")
        self.assertEqual(result["price_effect"], "105000.00")
        self.assertEqual(result["total_change"], "132500.00")
        self.assert_reconciled(result)

    def test_rolling_periods_midweek(self):
        periods = get_factor_periods("2026-08-26")
        self.assertEqual(periods["current_start"], "2026-08-19")
        self.assertEqual(periods["current_end"], "2026-08-25")
        self.assertEqual(periods["previous_start"], "2026-08-12")
        self.assertEqual(periods["previous_end"], "2026-08-18")

    def test_no_change(self):
        for key in ("average_active", "successful_payments", "revenue"):
            self.data["current"][key] = self.data["previous"][key]
        result = self.calculate()
        self.assertEqual([Decimal(result[key]) for key in ("base_effect", "frequency_effect", "price_effect")],
                         [Decimal(0)] * 3)
        self.assert_reconciled(result)

    def test_fractional_base_and_rounding(self):
        self.data["previous"].update(average_active="99.428571428571", successful_payments=17, revenue="5321.33")
        self.data["current"].update(average_active="91.857142857143", successful_payments=16, revenue="5110.29")
        result = self.calculate()
        self.assertEqual(result["status"], "ok")
        self.assert_reconciled(result)

    def test_price_increase_only(self):
        # Условные данные для проверки механики, не фактические данные ПРАЙМ.
        self.data["current"].update(average_active=10000, successful_payments=2000, revenue=650000)
        result = self.calculate()
        self.assertEqual(result["base_effect"], "0.00")
        self.assertEqual(result["frequency_effect"], "0.00")
        self.assertEqual(result["price_effect"], "100000.00")
        self.assert_reconciled(result)

    def test_missing_or_incomplete_data(self):
        for window in ("previous", "current"):
            with self.subTest(window=window):
                self.data[window]["data_complete"] = False
                result = self.calculate()
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("base_effect", result)
                self.data[window]["data_complete"] = True

    def test_wrong_date_range(self):
        self.data["current"]["period_end"] = "2026-06-08"
        self.assertEqual(self.calculate()["status"], "unavailable")

    def test_invalid_or_zero_inputs(self):
        original = self.data["current"].copy()
        for key, value in [
            ("average_active", 0), ("average_active", None),
            ("successful_payments", 0), ("successful_payments", 0.5),
            ("revenue", 0), ("revenue", -1), ("revenue", "NaN"),
        ]:
            with self.subTest(key=key, value=value):
                self.data["current"] = {**original, key: value}
                result = self.calculate()
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("total_change", result)

    def test_waterfall_reconciliation_and_render(self):
        fig = build_waterfall(self.calculate())
        bars = fig.axes[0].patches
        self.assertEqual(len(bars), 4)
        self.assertAlmostEqual(bars[0].get_height(), 55000)
        self.assertAlmostEqual(bars[1].get_y(), 27500)
        self.assertAlmostEqual(bars[3].get_height(), 132500)
        stream = BytesIO()
        fig.savefig(stream, format="png")
        self.assertGreater(len(stream.getvalue()), 1000)


class TestFactorStorage(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "test.sqlite"
        db_patch = patch.object(state, "DB_PATH", self.db)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.result = calculate_factor_analysis(REPORT_DATE, **self.data)

    def test_round_trip_and_upsert(self):
        state.save_factor_analysis(self.result)
        self.assertEqual(state.get_factor_analysis(REPORT_DATE), self.result)
        self.data["current"]["revenue"] = 690000
        new = calculate_factor_analysis(REPORT_DATE, **self.data)
        state.save_factor_analysis(new)
        self.assertEqual(state.get_factor_analysis(REPORT_DATE), new)
        self.assertEqual(state.list_factor_dates(), ["2026-06-08"])

    def test_replay_rolls_back_factor_result(self):
        state.init_db()
        with closing(state.connect()) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_success BEFORE UPDATE ON runs
                WHEN NEW.status = 'success'
                BEGIN SELECT RAISE(ABORT, 'factor write rollback'); END
            """)
        with patch.object(cli, "process_date", return_value={"factor_analysis": self.result, "business_report": {"report_date": REPORT_DATE.isoformat(), "factor_analysis": self.result}}),                 patch.object(cli, "logger"), redirect_stdout(StringIO()):
            with self.assertRaises(sqlite3.IntegrityError):
                cli.run_replay(REPORT_DATE, REPORT_DATE)
            self.assertIsNone(state.get_factor_analysis(REPORT_DATE))
            self.assertFalse(state.is_processed(REPORT_DATE))
            self.assertEqual(state.recent_runs()[0]["status"], "failed")
            with closing(state.connect()) as conn, conn:
                conn.execute("DROP TRIGGER fail_success")
            self.assertEqual(cli.run_replay(REPORT_DATE, REPORT_DATE), REPORT_DATE)
        self.assertTrue(state.is_processed(REPORT_DATE))
        self.assertEqual(state.get_factor_analysis(REPORT_DATE), self.result)

    def test_report_and_backfill_integration(self):
        with patch.object(cli, "process_date", return_value={"factor_analysis": self.result, "business_report": {"report_date": REPORT_DATE.isoformat(), "factor_analysis": self.result}}),                 patch.object(cli, "logger"):
            cli.run_report(REPORT_DATE, "week")
            cli.run_backfill(REPORT_DATE, REPORT_DATE, "week")
        self.assertEqual(state.get_factor_analysis(REPORT_DATE), self.result)
        self.assertFalse(state.is_processed(REPORT_DATE))
        self.assertEqual([r["status"] for r in state.recent_runs()], ["success", "success"])
        self.assertEqual(state.list_factor_dates(), ["2026-06-08"])

    def test_offline_cli_no_save_by_default(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PRIME_")}
        env.update(PRIME_STATE_DB=str(self.db), PRIME_LOG_PATH=str(self.root / "log.txt"),
                   PYTHONIOENCODING="utf-8")
        args = [sys.executable, "-m", "prime.project_cli", "factor", "--date",
                REPORT_DATE.isoformat(), "--input", str(FIXTURE.resolve())]
        result = subprocess.run(args, cwd=self.root, env=env, capture_output=True,
                                text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["total_change"], "132500.00")
        self.assertFalse(self.db.exists())
        saved = subprocess.run(args + ["--save"], cwd=self.root, env=env, capture_output=True,
                               text=True, encoding="utf-8", timeout=30)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertEqual(state.get_factor_analysis(REPORT_DATE), {**self.result, "source": "offline_input"})
        self.assertFalse(state.is_processed(REPORT_DATE))


if __name__ == "__main__":
    unittest.main()
