import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from prime import project_cli as cli
from prime import project_state as state


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "business_example.json"

def report(day):
    from prime.business_report import build_business_report
    return build_business_report(day, [])


class TestTransactionRecovery(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "state.sqlite"
        self.day = date(2026, 8, 24)
        self.next_day = self.day + timedelta(days=1)
        db_patch = patch.object(state, "DB_PATH", self.db)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        state.init_db()

    def run_replay(self, end=None):
        with redirect_stdout(StringIO()), patch.object(cli, "logger"):
            return cli.run_replay(self.day, end or self.next_day, FIXTURE)

    def subprocess_env(self):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("PRIME_")}
        env.update(
            PRIME_STATE_DB=str(self.db),
            PRIME_LOG_PATH=str(self.root / "monitor.log"),
            PYTHONIOENCODING="utf-8",
            TEST_PRIME_INPUT=str(FIXTURE),
        )
        return env

    def subprocess_replay(self):
        return subprocess.run(
            [sys.executable, "-m", "prime.project_cli", "replay",
             "--start", self.day.isoformat(), "--end", self.next_day.isoformat(), "--input", str(FIXTURE)],
            cwd=self.root, env=self.subprocess_env(), capture_output=True,
            text=True, encoding="utf-8", timeout=30,
        )

    def test_atomic_success(self):
        run_id = state.start_run("replay", self.day)
        state.complete_replay(run_id, self.day, business_result=report(self.day))
        self.assertTrue(state.is_processed(self.day))
        run = state.recent_runs()[0]
        self.assertEqual(run["status"], "success")
        with closing(state.connect()) as conn:
            processed = conn.execute(
                "SELECT processed_at FROM processed_days WHERE report_date = ?",
                (self.day.isoformat(),),
            ).fetchone()[0]
        self.assertEqual(processed, run["finished_at"])

    def test_wrong_run_rolls_back_date(self):
        run_id = state.start_run("replay", self.next_day)
        with self.assertRaises(RuntimeError):
            state.complete_replay(run_id, self.day, business_result=report(self.day))
        self.assertFalse(state.is_processed(self.day))
        self.assertEqual(state.recent_runs()[0]["status"], "running")

    def test_duplicate_date_is_upserted(self):
        state.complete_replay(state.start_run("replay", self.day), self.day, business_result=report(self.day))
        run_id = state.start_run("replay", self.day)
        state.complete_replay(run_id, self.day, business_result=report(self.day))
        self.assertTrue(state.is_processed(self.day))
        self.assertEqual(state.recent_runs()[0]["status"], "success")
        with closing(state.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM processed_days").fetchone()[0], 1)

    def test_failure_after_date_insert_rolls_back_and_retries(self):
        # Ошибка возникает на втором SQL-операторе, когда дата уже вставлена
        # в транзакцию, но статус запуска ещё не обновлён.
        with closing(state.connect()) as conn, conn:
            conn.execute("""
                CREATE TRIGGER fail_success BEFORE UPDATE ON runs
                WHEN NEW.status = 'success'
                BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated write failure"):
            self.run_replay()
        self.assertFalse(state.is_processed(self.day))
        self.assertEqual(state.recent_runs()[0]["status"], "failed")
        self.assertIn("simulated write failure", state.recent_runs()[0]["error"])
        with closing(state.connect()) as conn, conn:
            conn.execute("DROP TRIGGER fail_success")
        self.assertEqual(self.run_replay(), self.day)
        self.assertEqual(self.run_replay(), self.next_day)
        self.assertIsNone(self.run_replay())
        self.assertEqual([r["status"] for r in state.recent_runs()],
                         ["success", "success", "failed"])

    def test_processing_exception_retries_same_day(self):
        with patch.object(cli, "process_date", side_effect=ValueError("test failure")):
            with self.assertRaisesRegex(ValueError, "test failure"):
                self.run_replay()
        self.assertFalse(state.is_processed(self.day))
        self.assertEqual(state.recent_runs()[0]["status"], "failed")
        self.assertEqual(self.run_replay(), self.day)

    def test_crash_inside_transaction_recovers_on_next_process(self):
        # Завершаем отдельный процесс до второго SQL-оператора.
        # Незавершённая транзакция не должна оставить отметку даты.
        code = """
import os
from datetime import date
from prime import project_state as state
from prime import project_cli as cli
original_connect = state.connect
def connect_with_crash():
    conn = original_connect()
    def interrupt(sql):
        if "UPDATE runs" in sql and "status = 'success'" in sql:
            os._exit(73)
    conn.set_trace_callback(interrupt)
    return conn
state.connect = connect_with_crash
cli.run_replay(date(2026, 8, 24), date(2026, 8, 25), os.environ["TEST_PRIME_INPUT"])
"""
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=self.root,
            env=self.subprocess_env(), capture_output=True,
            text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertFalse(state.is_processed(self.day))
        self.assertEqual(state.recent_runs()[0]["status"], "running")
        result = self.subprocess_replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("report_date=2026-08-24", result.stdout)
        runs = state.recent_runs()
        self.assertEqual([r["status"] for r in runs], ["success", "failed"])
        self.assertEqual(runs[1]["error"], "Interrupted before completion")
        self.assertTrue(state.is_processed(self.day))
        self.assertFalse(state.is_processed(self.next_day))

    def test_parallel_replay_rejected_then_can_resume(self):
        with state.replay_lock():
            result = self.subprocess_replay()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Другой процесс replay уже выполняется", result.stderr)
            self.assertEqual(state.recent_runs(), [])
        result = self.subprocess_replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(state.is_processed(self.day))

    def test_existing_history_and_first_unprocessed_gap(self):
        previous = self.day - timedelta(days=1)
        old_run = state.start_run("replay", previous)
        state.mark_processed(previous)
        state.finish_run(old_run)
        # Запуск report не является replay и не должен считаться прерванным.
        report_run = state.start_run("report", self.day)
        state.mark_processed(self.next_day)
        self.assertEqual(self.run_replay(), self.day)
        self.assertEqual(self.run_replay(), self.next_day)
        self.assertIsNone(self.run_replay())
        runs = {r["run_id"]: r for r in state.recent_runs()}
        self.assertTrue(state.is_processed(previous))
        self.assertEqual(runs[old_run]["status"], "success")
        self.assertEqual(runs[report_run]["status"], "running")


if __name__ == "__main__":
    unittest.main()
