import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from prime import project_state as state


class TestProjectState(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_patch = patch.object(state, 'DB_PATH', Path(folder.name) / 'test.sqlite')
        db_patch.start()
        self.addCleanup(db_patch.stop)
        state.init_db()

    def test_processed_date(self):
        day = date(2026, 8, 24)
        self.assertFalse(state.is_processed(day))
        state.mark_processed(day)
        state.mark_processed(day)
        self.assertTrue(state.is_processed(day))

    def test_next_unprocessed_date(self):
        start = date(2026, 8, 24)
        end = date(2026, 8, 25)
        self.assertEqual(state.next_unprocessed_date(start, end), start)
        state.mark_processed(start)
        self.assertEqual(state.next_unprocessed_date(start, end), start)
        for day in (start, end):
            result = {"report_date": day.isoformat(), "status": "unavailable"}
            state.complete_replay(state.start_run("replay", day), day,
                                  business_result={"report_date": day.isoformat(), "factor_analysis": result})
        self.assertIsNone(state.next_unprocessed_date(start, end))

    def test_successful_run(self):
        run_id = state.start_run('report', date(2026, 8, 24))
        self.assertEqual(state.recent_runs()[0]['status'], 'running')
        state.finish_run(run_id)
        run = state.recent_runs()[0]
        self.assertEqual(run['status'], 'success')
        self.assertIsNotNone(run['finished_at'])
        self.assertIsNone(run['error'])

    def test_failed_run(self):
        run_id = state.start_run('replay', date(2026, 8, 24))
        state.fail_run(run_id, ValueError('test error'))
        run = state.recent_runs()[0]
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'test error')
        self.assertIsNotNone(run['finished_at'])

    def test_recent_runs_limit(self):
        first = state.start_run('report')
        second = state.start_run('replay')
        self.assertGreater(second, first)
        runs = state.recent_runs(limit=1)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]['run_id'], second)


if __name__ == '__main__':
    unittest.main()
