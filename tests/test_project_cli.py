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

    def run_cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'prime.project_cli', *args], cwd=self.root, capture_output=True, text=True, encoding='utf-8', env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})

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

    def test_backfill(self):
        result = self.run_cli('backfill', '--start', '2026-08-24', '--end', '2026-08-26')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rows('SELECT mode, status FROM runs ORDER BY run_id'), [('backfill', 'success')] * 3)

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
