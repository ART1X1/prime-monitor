"""Интеграционные проверки без подключения к учебной базе."""
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from prime import project_cli as cli, project_state as state, live_source
from prime.anomalies import DayFacts, MemoryStore, evaluate
from prime.business_report import build_business_report
from prime.checks import CheckedDay, DayStat, Payment, assess
from prime.inflation import load_publication_dates
from prime.inflation_analysis import latest_inflation

DAY = date(2026, 8, 24)
FIXTURE = Path(__file__).parent / "fixtures" / "business_example.json"


def aggregates(d):
    return [dict(date=(d - timedelta(days=i)).isoformat(), attempts=100,
                 successful=80, failed=10, refunded=10, revenue_minor=80*30000,
                 active_end=1000, payments_ok=True, subscriptions_ok=True, sessions=300)
            for i in range(14, 0, -1)]


def event_report(d, *, fired=True):
    report = build_business_report(d, aggregates(d))
    report["source"] = "live_postgresql"
    data_day = d - timedelta(days=1)
    store = MemoryStore()
    facts = DayFacts(100 if fired else 10, 100, 10, Decimal(24000), {"partner_telecom": 90, "other": 10} if fired else {})
    baseline = [DayFacts(10, 100, 10, Decimal(24000))] * 4
    evaluate(data_day, facts, baseline, True, store)
    report["anomaly_events"] = store.events
    report["quality_checks"] = [dict(date=data_day.isoformat(), code="calendar_gap", passed=True, detail="OK")]
    return report


class TestIntegration(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "state.sqlite"
        p = patch.object(state, "DB_PATH", path)
        p.start()
        self.addCleanup(p.stop)
        state.init_db()

    def count(self, table):
        with closing(state.connect()) as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_report_replay_storage_and_repeat(self):
        d = date(2026, 6, 8)
        with redirect_stdout(StringIO()):
            result = cli.run_report(d, "day", FIXTURE)["business_report"]
            self.assertEqual(state.get_business_report(d), result)
            self.assertEqual(state.get_factor_analysis(d), result["factor_analysis"])
            self.assertEqual(cli.run_replay(d, d, FIXTURE), d)
            self.assertIsNone(cli.run_replay(d, d, FIXTURE))
            cli.run_backfill(d, d, "week", FIXTURE)
        self.assertEqual(self.count("business_results"), 1)
        self.assertEqual(self.count("factor_results"), 1)
        self.assertEqual(self.count("quality_history"), 42)
        self.assertEqual(result["comparisons"]["week"]["current"]["metrics"]["decline_rate"], .1)
        self.assertAlmostEqual(result["comparisons"]["week"]["current"]["metrics"]["refund_rate"], 4/144)

    def test_notification_order_repeat_and_backfill(self):
        for order in ((DAY, DAY-timedelta(days=1)), (DAY-timedelta(days=1), DAY)):
            with closing(state.connect()) as conn, conn:
                for table in ("anomaly_events", "notification_queue", "notification_incident_days"):
                    conn.execute(f"DELETE FROM {table}")
            for d in order:
                r = event_report(d)
                state.finish_run(state.start_run("backfill", d), business_result=r)
            self.assertEqual(self.count("notification_queue"), 0)
            for d in (*order, order[0]):
                r = event_report(d)
                state.finish_run(state.start_run("report", d), business_result=r)
            self.assertEqual(self.count("notification_queue"), 1)
            self.assertEqual(self.count("anomaly_events"), 2)
            event = state.anomaly_history()[0]
            self.assertEqual(event["leading_channels"], ["partner_telecom"])
            self.assertEqual(event["leading_channel_share"], .9)
            # A later absence of the anomaly cannot delete original history.
            d = order[0]
            state.finish_run(state.start_run("backfill", d), business_result=event_report(d, fired=False))
            self.assertEqual(self.count("anomaly_events"), 2)

    def test_queue_rolls_back_with_report(self):
        with closing(state.connect()) as conn, conn:
            conn.execute("""CREATE TRIGGER prevent_finish BEFORE UPDATE ON runs
            WHEN NEW.status='success' BEGIN SELECT RAISE(ABORT, 'test crash'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            state.complete_replay(state.start_run("replay", DAY), DAY, business_result=event_report(DAY))
        for table in ("notification_queue", "notification_incident_days", "anomaly_events",
                      "business_results", "factor_results", "processed_days", "quality_history"):
            self.assertEqual(self.count(table), 0)

    def test_rates_and_week_weighting(self):
        rows = aggregates(DAY)
        rows[-1].update(attempts=10, successful=1, failed=8, refunded=1, revenue_minor=30000)
        r = build_business_report(DAY, rows)
        day = r["comparisons"]["day"]["current"]["metrics"]
        week = r["comparisons"]["week"]["current"]["metrics"]
        self.assertEqual(day["decline_rate"], .8)
        self.assertEqual(day["refund_rate"], .5)
        self.assertAlmostEqual(week["decline_rate"], 68/610)
        self.assertAlmostEqual(week["refund_rate"], 61/542)
        self.assertEqual(len(day), 8)
        rows[-1].update(attempts=10, successful=0, failed=10, refunded=0, revenue_minor=0)
        day = build_business_report(DAY, rows)["comparisons"]["day"]["current"]["metrics"]
        self.assertEqual(day["decline_rate"], 1)
        self.assertIsNone(day["refund_rate"])

    def test_inflation_release_changes_using_real_calendar(self):
        releases = [{"month": m.isoformat()[:7], "published_at": published.isoformat(), "inflation_pct": 5}
                    for m, published in load_publication_dates().items()]
        for d, expected in [(date(2026, 8, 12), date(2026, 6, 1)),
                            (date(2026, 8, 13), date(2026, 7, 1)),
                            (date(2026, 6, 10), date(2026, 4, 1))]:
            self.assertEqual(latest_inflation(releases, d)[0], expected)

    def test_price_increase_and_missing_april(self):
        d = date(2026, 3, 2)
        rows = aggregates(d)
        for i, row in enumerate(rows):
            row["revenue_minor"] = row["successful"] * (27500 if i < 7 else 32500)
        factor = build_business_report(d, rows)["factor_analysis"]
        self.assertEqual(factor["price_effect"], "28000.00")
        self.assertEqual(sum(Decimal(factor[k]) for k in ("base_effect","frequency_effect","price_effect")), Decimal(factor["total_change"]))
        for d in (date(2026, 4, 15), date(2026, 4, 16), date(2026, 4, 17)):
            rows = aggregates(d)
            for row in rows:
                if row["date"] in ("2026-04-14", "2026-04-15"):
                    row["payments_ok"] = False
            r = build_business_report(d, rows)
            self.assertIsNone(r["comparisons"]["week"]["current"]["metrics"]["revenue"])
            self.assertEqual(r["comparisons"]["week"]["current"]["metrics"]["average_active"], 1000)
            self.assertEqual(r["factor_analysis"]["status"], "unavailable")

    def test_live_quality_and_inflation_windows_do_not_overlap(self):
        d = date(2026, 8, 13)
        engine = Mock()
        calls = []
        missing_day = d - timedelta(days=1)
        def checks(start, end, *, engine, payments_only=False):
            calls.append((start, end, payments_only))
            result = {}
            for offset in range((end-start).days):
                day = start + timedelta(days=offset)
                moment = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
                raw = [Payment(str(i), str(i), moment + timedelta(hours=i), Decimal(300), "success") for i in range(24)]
                if day == missing_day:
                    raw = raw[:5]
                ref = [DayStat(day-timedelta(days=1),24,24,0,23)]
                revenue = Decimal(300*len(raw))
                result[day] = CheckedDay(raw, assess([day], raw, ref, 0, 100, revenue, revenue), None if payments_only else 100)
            return result
        sub = {"subscription_id": "s", "started_at": datetime(2025,1,1,tzinfo=timezone.utc), "ended_at": None}
        release = [{"month":"2026-07", "published_at":"2026-08-12", "inflation_pct":5}]
        with patch.object(live_source,"get_engine",return_value=engine), \
             patch.object(live_source,"check_daily_periods",side_effect=checks), \
             patch.object(live_source,"_subscription_rows",return_value=[sub]), \
             patch.object(live_source,"load_service_usage",return_value={"sessions_per_100":100}):
            report = live_source.load_live_report(d, inflation_rows=release)
        self.assertEqual(calls[0], (date(2026,7,30),d,False))
        self.assertIn((date(2026,7,1),date(2026,7,30),True),calls)
        self.assertIn((date(2025,7,1),date(2025,8,1),True),calls)
        self.assertIsNone(report["comparisons"]["day"]["current"]["metrics"]["revenue"])
        self.assertEqual(report["comparisons"]["day"]["current"]["metrics"]["average_active"],1)
        self.assertEqual(report["inflation"]["status"],"ok")
        self.assertTrue(any(not c["passed"] and c["date"] == missing_day.isoformat() and c["code"] == "day_completeness" for c in report["quality_checks"]))
        engine.dispose.assert_called_once()

    def test_control_dates_normal_and_incomplete_day(self):
        normal = date(2026, 6, 10)
        ordinary = event_report(normal, fired=False)
        with patch.object(live_source, "load_live_report", return_value=ordinary), \
             patch("prime.anomalies.load_facts", return_value=(DayFacts(10,100,10,Decimal(24000)),
                   [DayFacts(10,100,10,Decimal(24000))]*4)), redirect_stdout(StringIO()):
            result = cli.run_report(normal, "week")["business_report"]
        self.assertEqual(result["warnings"], [])
        d = date(2026, 8, 31)
        rows = aggregates(d)
        rows[-1]["payments_ok"] = False
        incomplete = build_business_report(d, rows)
        incomplete["source"] = "live_postgresql"
        incomplete["quality_checks"] = [{"code":"day_completeness", "date":"2026-08-30",
                                         "passed":False, "detail":"Неполная выгрузка"}]
        with patch.object(live_source, "load_live_report", return_value=incomplete), \
             patch("prime.anomalies.load_facts") as facts, redirect_stdout(StringIO()):
            report = cli.run_report(d, "day")["business_report"]
            facts.assert_not_called()
        self.assertIn("2026-08-30", report["quality_warnings"][0])
        self.assertIsNone(report["comparisons"]["day"]["current"]["metrics"]["revenue"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["anomaly_status"], "quality_failed")

    def test_offline_does_not_access_network(self):
        with patch.object(live_source, "get_engine") as engine, \
             patch.object(live_source, "load_inflation") as inflation, redirect_stdout(StringIO()):
            cli.run_report(date(2026,6,8),"day",FIXTURE)
        engine.assert_not_called()
        inflation.assert_not_called()

    def test_dashboard_filters_legacy_metric(self):
        from dashboard import metric_history
        dates = ["2026-08-22", "2026-08-23", "2026-08-24"]
        for d in dates:
            rpt = event_report(date.fromisoformat(d))
            if d == dates[0]:
                rpt["comparisons"]["day"]["current"]["metrics"].pop("decline_rate")
                rpt["comparisons"]["day"]["current"]["metrics"]["failure_rate"] = .2
            state.save_business_report(rpt)
        result = metric_history(dates, dates[1], date.fromisoformat(dates[0]),
                                date.fromisoformat(dates[2]), "day", "decline_rate", 100, "live_postgresql")
        self.assertEqual(result, [(dates[0], None), (dates[1], 10.0)])


if __name__ == "__main__":
    unittest.main()
