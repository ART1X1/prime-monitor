"""Локальная проверка журнала без сети."""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from prime.project_logging import log_checks


class MonitoringLogTest(unittest.TestCase):
    def test_offline_log(self):
        src = Path(__file__).resolve().parent
        with TemporaryDirectory() as folder:
            env = {k: v for k, v in os.environ.items() if not k.startswith("PRIME_")}
            result = subprocess.run(
                [sys.executable, "-m", "prime.project_cli", "backfill",
                 "--start", "2026-06-08", "--end", "2026-06-08",
                 "--input", str(src / "fixtures/business_example.json")],
                env={**env, "PYTHONPATH": str(src.parent / "src") + os.pathsep + os.getenv("PYTHONPATH", ""),
                     "PRIME_TELEGRAM_TOKEN": "private-example",
                     "PYTHONIOENCODING": "utf-8", "PRIME_DSN": "example-dsn-only"},
                cwd=folder, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            log = (Path(folder) / "logs/prime-monitor.log").read_text(encoding="utf-8")
            self.assertIn("backfill", log)
            self.assertIn("загружено дневных строк 14", log)
            self.assertIn("42 из 42", log)
            self.assertIn("в очередь 0", log)
            self.assertNotIn("private-example", log)
            self.assertNotIn("example-dsn-only", log)

    def test_incomplete_history_is_not_a_quiet_day(self):
        data = {"report_date": "2026-04-15", "anomaly_status": "quality_failed",
                "quality_checks": [{"code": "calendar_gap", "passed": False, "date": "2026-04-14"}]}
        with self.assertLogs("prime_monitor", level="INFO") as found:
            log_checks(data)
        text = "\n".join(found.output)
        self.assertIn("2026-04-14/calendar_gap", text)
        self.assertIn("пропущена", text)
        self.assertNotIn("найдено 0", text)
