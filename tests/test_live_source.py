import sqlite3
import unittest
from datetime import date
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from prime.live_source import read_daily


class TestLiveSource(unittest.TestCase):
    def test_daily(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite'
            with closing(sqlite3.connect(path)) as conn:
                conn.executescript("""
                create table payments(paid_at text, amount text, status text);
                create table subscriptions(started_at text, ended_at text);
                create table sessions(day text, valid_sessions integer);
                insert into payments values ('2026-08-23T00:00:00.000000+00:00','99.99','success'), ('2026-08-23T01:00:00.000000+00:00','99.99','failed'), ('2026-08-24T00:00:00.000000+00:00','100','success');
                insert into subscriptions values ('2026-08-22T00:00:00.000000+00:00',null), ('2026-08-22T00:00:00.000000+00:00','2026-08-23T12:00:00.000000+00:00');
                insert into sessions values ('2026-08-23',12);
                """)
            args = (path, date(2026,8,23), date(2026,8,24))
            row = read_daily(*args, confirmed=True)[0]
            self.assertEqual((row['attempts'],row['successful'],row['revenue_minor'],row['active_end'],row['sessions']), (2,1,9999,1,12))
            self.assertTrue(row['payments_ok'])
            self.assertFalse(read_daily(*args)[0]['payments_ok'])
