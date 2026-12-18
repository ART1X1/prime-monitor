import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import sqlite3


class TestProjectCLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_cli(self, *args, **settings):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("PRIME_")}
        env.update(settings)
        env["PYTHONIOENCODING"] = "utf-8"
        if args[0] in {"report", "replay", "backfill"}:
            args += ("--input", str(Path(__file__).resolve().parent / "fixtures" / "business_example.json"))
        return subprocess.run(
            [sys.executable, "-m", "prime.project_cli", *args],
            cwd=self.root, capture_output=True, text=True,
            encoding="utf-8", env=env, timeout=30,
        )

    def rows(self, query):
        conn = sqlite3.connect(self.root / 'data' / 'monitoring.sqlite')
        try:
            return conn.execute(query).fetchall()
        finally:
            conn.close()

    def test_report(self):
        result = self.run_cli('report', '--date', '2026-08-24', '--period', 'week')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('current=2026-08-17..2026-08-23', result.stdout)
        self.assertIn('previous=2026-08-10..2026-08-16', result.stdout)
        self.assertEqual(self.rows('SELECT mode, status FROM runs'), [('report', 'success')])
        self.assertIn('completed', (self.root / 'logs' / 'prime-monitor.log').read_text(encoding='utf-8'))

    def test_replay(self):
        args = ('replay', '--start', '2026-08-24', '--end', '2026-08-25')
        for _ in range(3):
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rows('SELECT report_date FROM processed_days ORDER BY report_date'), [('2026-08-24',), ('2026-08-25',)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM runs'), [(2,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM business_results'), [(2,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM factor_results'), [(2,)])

    def test_backfill(self):
        result = self.run_cli('backfill', '--start', '2026-08-24', '--end', '2026-08-26')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rows('SELECT mode, status FROM runs ORDER BY run_id'), [('backfill', 'success')] * 3)

    def test_configured_replay(self):
        settings = {
            "PRIME_REPLAY_START": "2026-08-25",
            "PRIME_REPLAY_END": "2026-08-25",
            "PRIME_STATE_DB": "custom/state.sqlite",
            "PRIME_LOG_PATH": "custom/monitor.log",
        }
        result = self.run_cli("replay", **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("report_date=2026-08-25", result.stdout)
        conn = sqlite3.connect(self.root / "custom" / "state.sqlite")
        try:
            self.assertEqual(conn.execute("SELECT report_date FROM processed_days").fetchall(),
                             [("2026-08-25",)])
        finally:
            conn.close()
        result = self.run_cli("replay", **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Replay complete", (self.root / "custom" / "monitor.log").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "data").exists())
        self.assertFalse((self.root / "logs").exists())

    def test_replay_reads_dotenv(self):
        (self.root / ".env").write_text(
            "PRIME_REPLAY_START=2026-08-27\nPRIME_REPLAY_END=2026-08-27\n",
            encoding="utf-8",
        )
        result = self.run_cli("replay")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("report_date=2026-08-27", result.stdout)

    def test_cli_overrides_configuration(self):
        result = self.run_cli("replay", "--start", "2026-08-26", "--end", "2026-08-26",
                              PRIME_REPLAY_START="2026-08-25", PRIME_REPLAY_END="2026-08-25")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("report_date=2026-08-26", result.stdout)

    def test_invalid_date(self):
        result = self.run_cli('report', '--date', '2026-02-30')
        self.assertEqual(result.returncode, 2)
        self.assertIn('YYYY-MM-DD', result.stderr)

    def test_invalid_range(self):
        result = self.run_cli('replay', '--start', '2026-08-25', '--end', '2026-08-24')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Дата начала не может быть позже даты окончания', result.stderr)


if __name__ == '__main__':
    unittest.main()
