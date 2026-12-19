import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import FunctionTestCase
from unittest.mock import Mock, patch

from prime import checks, live_source, source_storage
from prime.business_report import build_business_report
from prime.project_state import _write_business_report, init_db
from prime import project_state as state

DAY = date(2026, 6, 1)
AT = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)


def inputs(amount="300.00"):
    p = checks.Payment("p1", "s1", AT, Decimal(amount), "success")
    data = checks.CheckedDay([p], checks.Report([], {}), 8, 41)
    subscriptions = [dict(subscription_id="s1", started_at=AT, ended_at=None)]
    row = dict(date=str(DAY), attempts=1, successful=1, failed=0, refunded=0,
               revenue_minor=int(p.amount * 100), payments_ok=True, subscriptions_ok=True,
               active_end=1, sessions=8)
    return {DAY:data}, subscriptions, {DAY:row}


def test_repeat_and_replacement():
    with closing(sqlite3.connect(":memory:")) as conn:
        for amount in ("300.00","300.00","305.00"):
            with conn:
                source_storage.save_inputs(conn,*inputs(amount))
        assert conn.execute("select count(*) from source_subscriptions").fetchone()[0]==1
        rows=conn.execute("select revenue_minor, payment_rows from source_days").fetchall()
        assert len(rows)==1 and rows[0][0]==30500
        assert json.loads(rows[0][1])[0][3]=="305.00"


def test_incomplete_and_inflation():
    with closing(sqlite3.connect(":memory:")) as conn:
        days,subs,rows=inputs()
        rows[DAY]["payments_ok"]=False
        source_storage.save_inputs(conn,days,subs,rows)
        another=date(2026,6,2)
        source_storage.save_inputs(conn,{another:days[DAY]},subs,{DAY:inputs()[2][DAY]})
        assert conn.execute("select revenue_minor, valid_sessions from source_days").fetchone()==(None,8)


def test_same_transaction():
    from tempfile import TemporaryDirectory
    from pathlib import Path
    with TemporaryDirectory() as tmp, patch.object(state, "DB_PATH", Path(tmp)/"test.sqlite"):
        init_db()
        report=build_business_report(DAY,[])
        report["_inputs"]=inputs()
        with closing(state.connect()) as conn, conn:
            _write_business_report(conn,report,str(DAY))
        assert "_inputs" not in report
        bad=build_business_report(DAY,[])
        bad["_inputs"]=inputs("501.00")
        bad["factor_analysis"]["report_date"]="2000-01-01"
        try:
            with closing(state.connect()) as conn,conn:
                _write_business_report(conn,bad,str(DAY))
        except ValueError:
            pass
        else:
            raise AssertionError("Проверка отката не сработала")
        with closing(state.connect()) as conn:
            assert conn.execute("select revenue_minor from source_days").fetchone()[0]==30000
            assert "_inputs" not in state.get_business_report(DAY)


def test_sessions_grouping():
    conn=Mock()
    conn.execute.return_value=[SimpleNamespace(day=DAY, valid=8, invalid=2),
                               SimpleNamespace(day=None,week_number=0,valid=41)]
    days,weeks=checks.session_counts(conn,DAY,{})
    assert days[DAY]==(2,8) and weeks[0]==41
    assert "count(distinct usage_id)" in str(conn.execute.call_args.args[0])
    conn.execute.assert_called_once()


def test_conflicts():
    p=inputs()[0][DAY].payments[0]
    q=inputs("311.00")[0][DAY].payments[0]
    assert checks._conflict_ids([p,p])==set()
    assert checks._conflict_ids([p,p,q])=={"p1"}
    assert checks._exact_extra_copies([p,p,q])==1
    assert checks._one_copy([p,p,q])==[p,q]


def load_tests(loader, tests, pattern):
    for func in (test_repeat_and_replacement,test_incomplete_and_inflation,test_same_transaction,
                 test_sessions_grouping,test_conflicts):
        tests.addTest(FunctionTestCase(func))
    return tests
