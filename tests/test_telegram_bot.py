"""Проверки без Telegram и PostgreSQL. Отправка заменена записью в список."""
import json
import os
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

from prime import bot_jobs as jobs, bot_menu as menu, telegram_bot as tg
from prime import project_state as state
from prime.business_report import build_business_report
from prime.bot_report import metric_line, report_text, quality_text
from prime.config import load_settings

START = date(2026, 3, 1)
CHAT = 987654


def example(d):
    days = [dict(date=str(d-timedelta(days=i)), attempts=100, successful=80, failed=10,
                 refunded=10, revenue_minor=2400000, active_end=1000, payments_ok=True,
                 subscriptions_ok=True) for i in range(14,0,-1)]
    report = build_business_report(d, days)
    report.update(source="live_postgresql", anomaly_events=[], quality_checks=[], warnings=[])
    return report


def event(d):
    return dict(data_date=str(d-timedelta(days=1)), rule="cancellations",
                detail="Массовые отмены в группе <канал> & другое")


class TelegramTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(state, "DB_PATH", Path(tmp.name)/"test.sqlite"))
        self.enterContext(patch.dict(os.environ, {
            "PRIME_REPLAY_START":str(START), "PRIME_REPLAY_END":"2026-08-31",
            "PRIME_TELEGRAM_TOKEN":"", "PRIME_TELEGRAM_CHAT_ID":str(CHAT), "PRIME_DSN":""
        }))
        self.enterContext(patch.object(jobs.cli, "process_date", side_effect=self.process))
        self.enterContext(patch.object(tg, "urlopen", side_effect=AssertionError("network")))
        self.sent = []
        self.saved = {}
        jobs.init()

    def process(self, day, period):
        r = self.saved.get(str(day)) or example(day)
        return dict(business_report=r, factor_analysis=r["factor_analysis"])

    def send(self, chat, text, buttons=None):
        self.assertEqual(chat, CHAT)
        self.sent.append(text)

    def morning(self, i):
        return jobs.morning(CHAT, self.send, menu.render, str(date(2026,12,19)+timedelta(days=i)))

    def test_schedule_and_week(self):
        self.assertFalse(jobs.due(datetime(2026,12,19,8,59,59)))
        self.assertTrue(jobs.due(datetime(2026,12,19,9)))
        for i in range(14):
            self.assertEqual(self.morning(i), str(START+timedelta(days=i)))
            self.assertIsNone(self.morning(i))
            self.assertEqual(len(self.sent), i+1+(i+1)//7)
        self.assertIn("28.02.2026", self.sent[0])
        self.assertIn("Неделя  ·  07.03.2026", self.sent[7])
        self.assertIn("28.02.2026 – 06.03.2026", self.sent[7])
        self.assertIn("Неделя  ·  14.03.2026", self.sent[-1])
        self.assertFalse(jobs.due(datetime(2026,12,19,10)))

    def test_manual_does_not_advance(self):
        edit = Mock()
        menu.answer("week:2026-08-23", CHAT, None, self.send, edit)
        calls = jobs.cli.process_date.call_count
        menu.answer("day:2026-08-23", CHAT, None, self.send, edit)
        self.assertEqual(calls, jobs.cli.process_date.call_count)
        self.assertFalse(state.is_processed(date(2026,8,23)))
        self.assertEqual(self.morning(0), str(START))

    def test_restart_after_failed_weekly(self):
        for i in range(6):
            self.morning(i)
        def fail_week(chat, text, buttons=None):
            if "Неделя  ·" in text:
                raise ConnectionError
            self.send(chat,text,buttons)
        with self.assertRaises(ConnectionError):
            jobs.morning(CHAT, fail_week, menu.render, "2026-12-25")
        self.assertEqual(len(self.sent),7)
        jobs.init()
        self.assertEqual(self.morning(6), "2026-03-07")
        self.assertEqual(len(self.sent),8)
        self.assertIn("Неделя", self.sent[-1])
        self.assertEqual(jobs.cli.process_date.call_count,7)

    def test_failure_does_not_skip(self):
        jobs.cli.process_date.side_effect = RuntimeError("offline")
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.morning(0)
        self.assertEqual(len(self.sent),1)
        jobs.cli.process_date.side_effect = self.process
        self.assertEqual(self.morning(1), str(START))
        self.assertIsNone(self.morning(1))
        self.assertEqual(self.morning(2), "2026-03-02")

    def test_end_of_history(self):
        with patch.dict(os.environ, {"PRIME_REPLAY_END":str(START)}):
            self.morning(0)
            self.assertIsNone(self.morning(1))
            self.assertEqual(len(self.sent),1)

    def test_alerts_once_and_only_after_send(self):
        for i in (0,1):
            d=START+timedelta(days=i)
            self.saved[str(d)] = dict(example(d), anomaly_events=[event(d)])
        def fail(chat,text,buttons=None):
            if "Аномалия" in text:
                raise ConnectionError
            self.send(chat,text,buttons)
        with self.assertRaises(ConnectionError):
            jobs.morning(CHAT, fail, menu.render, "2026-12-19")
        with closing(state.connect()) as db:
            self.assertIsNone(db.execute("SELECT sent_at FROM notification_queue").fetchone()[0])
        self.morning(0)
        self.morning(1)
        self.assertEqual(len(self.sent),3)
        self.assertIn("&lt;канал&gt;",self.sent[1])
        with closing(state.connect()) as db:
            self.assertEqual(db.execute("SELECT count(sent_at) FROM notification_queue").fetchone()[0],1)

    def test_archived_events_reverse(self):
        for i in (0,1):
            d = START+timedelta(days=i)
            self.saved[str(d)] = dict(example(d), anomaly_events=[event(d)])
        for k in ("day:2026-03-02","week:2026-03-01","day:2026-03-02"):
            menu.answer(k, CHAT, self.saved, self.send, Mock())
        self.assertEqual(len(self.sent),1)
        jobs.cli.process_date.assert_not_called()

    def test_quality_once(self):
        issue = dict(date="2026-04-14",passed=False,code="calendar_gap")
        r = dict(example(START),quality_checks=[issue,dict(issue,code="sessions_present")])
        jobs.notices(CHAT, r, self.send, {})
        jobs.notices(CHAT, r, self.send, {})
        self.assertEqual(len(self.sent),1)
        self.assertIn("14.04.2026",self.sent[0])
        self.assertIn("нет платежей", quality_text(r))

    def test_connection_retry(self):
        with patch.object(jobs.cli,"run_report",side_effect=[RuntimeError("server closed the connection unexpectedly"),None]) as run, patch.object(jobs.time,"sleep") as pause:
            jobs.calculate(START)
            self.assertEqual(run.call_count,2)
            pause.assert_called_once_with(15)
        self.assertFalse(jobs.interrupted(RuntimeError("password authentication failed, connection reset")))

    def test_private_chat_and_calendar(self):
        with patch.object(tg,"api", return_value=True) as api:
            for chat, user, kind in [(111,111,"private"),(CHAT,123,"private"),(-100,CHAT,"group")]:
                tg.handle({"message":{"chat":{"id":chat,"type":kind},"from":{"id":user},"text":"/start"}},CHAT,self.saved)
            api.assert_not_called()
            msg = {"chat":{"id":CHAT,"type":"private"},"from":{"id":CHAT},"text":"/start","message_id":1}
            tg.handle({"message":msg},CHAT,self.saved)
            self.assertEqual(api.call_args.args[0],"sendMessage")
            self.saved[str(START)] = example(START)
            tg.handle({"callback_query":{"message":msg,"from":{"id":CHAT},"data":"calendar","id":"x"}},CHAT,self.saved)
            self.assertEqual(api.call_args.args[0],"editMessageText")
            keys=api.call_args.kwargs["reply_markup"]["inline_keyboard"]
            self.assertTrue(any(k["callback_data"]=="pick:2026-03-01" for row in keys for k in row))

    def test_offline_and_invalid_dates(self):
        edit=Mock()
        for act in ("pick:2026-02-29", "day:2026-09-01", "pick:2025-01-06","day:2026-04-10"):
            menu.answer(act, CHAT, {}, self.send, edit)
        self.assertEqual(edit.call_count,4)
        jobs.cli.process_date.assert_not_called()
        self.assertEqual(menu.action_text("24.08.2026"),"pick:2026-08-24")
        self.assertEqual(menu.action_text("2026-08-24"),"pick:2026-08-24")
        self.assertIn("п. п.",metric_line("refund_rate",.11,.1))
        self.assertIn("нет данных",metric_line("revenue",None,0))
        self.assertIn("Отказы",report_text(example(START)))

    def test_one_account_only(self):
        with patch.dict(os.environ,{"PRIME_TELEGRAM_CHAT_ID":"-100"}):
            self.assertRaises(ValueError,tg.owner)
        self.assertEqual(tg.owner(), CHAT)

    def test_api_payload_and_long_polling(self):
        reply=Mock()
        reply.read.return_value=b'{"ok":true,"result":[]}'
        http=Mock()
        http.return_value.__enter__=Mock(return_value=reply)
        http.return_value.__exit__=Mock(return_value=False)
        with patch.object(tg,"urlopen",http), patch.dict(os.environ,{"PRIME_TELEGRAM_TOKEN":"111:"+"x"*35}):
            self.assertEqual(tg.updates(31,12), [])
            q=json.loads(http.call_args.args[0].data)
            self.assertEqual(q["offset"],31)
            self.assertEqual(q["timeout"],12)
            self.assertEqual(q["allowed_updates"],["message","callback_query"])
            tg.send(CHAT,*menu.render(example(START),"day"))
            q=json.loads(http.call_args.args[0].data)
            self.assertEqual(q["chat_id"],CHAT)
            self.assertIn("inline_keyboard",q["reply_markup"])
            self.assertLess(len(q["text"]),4096)

    def test_pair_only_private_owner_with_code(self):
        msg = {"chat":{"id":CHAT, "type":"private"}, "from":{"id":CHAT}, "text":"/start abc123"}
        batch = [{"update_id":1, "message":dict(msg,text="/start")},
                 {"update_id":2, "message":dict(msg,chat={"id":-111,"type":"group"})},
                 {"update_id":3, "message":msg}]
        with TemporaryDirectory() as d, patch.object(tg,"getpass",return_value="test_only"), \
             patch.object(tg.secrets,"token_hex",return_value="abc123"), \
             patch.object(tg,"updates",return_value=batch), patch.object(tg,"api",side_effect=[{"username":"qa_bot"},{}]), \
             patch.object(tg,"Path",return_value=Path(d)/".env"), patch("builtins.print"):
            tg.link()
            settings=load_settings(Path(d)/".env")
            self.assertEqual(settings.telegram_chat_id,str(CHAT))
            self.assertIn(str(CHAT),(Path(d)/".env").read_text())

    def test_demo_loop_never_schedules(self):
        msg = {"chat":{"id":CHAT,"type":"private"},"from":{"id":CHAT},"text":"/start"}
        updates=Mock(side_effect=[[{"update_id":91,"message":msg}],KeyboardInterrupt()])
        with patch.object(tg,"updates",updates),patch.object(tg,"api",side_effect=[{"username":"qa","id":9},{}]), \
             patch.object(tg,"send") as send,patch.object(tg,"daily") as task,patch("builtins.print"):
            self.assertRaises(KeyboardInterrupt,tg.poll,{str(START):example(START)})
            task.assert_not_called()
            self.assertEqual(send.call_count,1)
            self.assertEqual(jobs.get_value("offset:9"),"92")

    def test_morning_keys_open_new_message(self):
        r=example(START)
        text, layout=tg.morning_card(r,"day")
        for row in layout["inline_keyboard"]:
            for b in row:
                self.assertTrue(b["callback_data"].startswith("open:"))
                self.assertLessEqual(len(b["callback_data"].encode()),64)
        self.assertIn("Было → стало",menu.compare(r,"day"))

    def test_day_before_start_and_after_end_are_rejected(self):
        self.assertNotIn("pick:2025-01-06",str(menu.month_view("2025-01",None)))
        self.assertIn("pick:2025-01-07",str(menu.month_view("2025-01",None)))
        self.assertNotIn("pick:2026-09-01",str(menu.month_view("2026-08",None)))


    def test_telegram_rate_limit(self):
        reply = Mock()
        delay = b'{"ok":false,"error_code":429,"parameters":{"retry_after":2}}'
        reply.read.side_effect = [delay, b'{"ok":true,"result":true}', delay, delay]
        http = Mock()
        http.return_value.__enter__ = Mock(return_value=reply)
        http.return_value.__exit__ = Mock(return_value=False)
        with patch.object(tg, "urlopen", http), patch.dict(os.environ, {"PRIME_TELEGRAM_TOKEN":"111:"+"x"*35}), patch.object(tg.time, "sleep") as pause:
            self.assertTrue(tg.send(CHAT, "Отчёт"))
            pause.assert_called_once_with(3)
            self.assertRaises(ConnectionError, tg.send, CHAT, "Ещё отчёт")
            self.assertEqual(http.call_count, 4)
            self.assertEqual(pause.call_count, 2)

    def test_schedule_pause_and_resume(self):
        def choose(action):
            edit = Mock()
            menu.answer(action, CHAT, None, self.send, edit)
            return edit.call_args.args[0]
        self.assertIn("01.03.2026", choose("schedule"))
        self.assertIn("паузе", choose("pause"))
        self.assertFalse(jobs.due(datetime(2026,12,19,10)))
        jobs.init()
        self.assertFalse(jobs.due(datetime(2026,12,20,10)))
        self.assertIn("включена", choose("resume"))
        self.assertTrue(jobs.due(datetime(2026,12,20,10)))
        for i in range(6):
            self.morning(i)
        text = choose("schedule")
        self.assertIn("07.03.2026", text)
        self.assertIn("день + неделя", text)

    def test_demo_cannot_change_schedule(self):
        jobs.set_value("paused", "1")
        edit = Mock()
        menu.answer("resume", CHAT, {}, self.send, edit)
        self.assertEqual(jobs.get_value("paused"), "1")
        self.assertIn("Тестовый режим", edit.call_args.args[0])
        self.assertEqual(menu.action_text("/schedule"), "schedule")

    def test_alerts_view_makes_no_requests(self):
        d = START
        self.saved[str(d)] = dict(example(d), anomaly_events=[event(d)])
        state.save_business_report(self.saved[str(d)])
        for src in (None, self.saved):
            edit = Mock()
            menu.answer("alerts", CHAT, src, self.send, edit)
            answer, buttons = edit.call_args.args
            self.assertIn("01.03.2026", answer)
            self.assertIn("&lt;канал&gt;", answer)
            self.assertIn("events:2026-03-01", str(buttons))
        self.assertEqual(self.sent, [])
        jobs.cli.process_date.assert_not_called()
        self.assertEqual(menu.action_text("/alerts"), "alerts")

    def test_schedule_completion_status(self):
        with patch.dict(os.environ, {"PRIME_REPLAY_END":str(START)}):
            self.morning(0)
            text, keys = menu.schedule(None)
            self.assertIn("завершена", text)
            self.assertNotIn("pause", str(keys))

    def test_missing_previous_week_is_explained(self):
        report = example(date(2026, 4, 25))
        report["quality_checks"] = [
            {"date": day, "code": code, "passed": False}
            for day in ("2026-04-14", "2026-04-15")
            for code in ("calendar_gap", "sessions_present")
        ]
        report["comparisons"]["week"]["previous"]["metrics"]["revenue"] = None
        report["factor_analysis"] = {"status": "unavailable"}
        jobs.notices(CHAT, report, self.send, {})
        jobs.notices(CHAT, report, self.send, {})
        self.assertEqual(len(self.sent), 1)
        alert = self.sent[0]
        self.assertIn("25.04.2026", alert)
        self.assertIn("Предыдущая неделя", alert)
        self.assertIn("11.04.2026 – 17.04.2026", alert)
        self.assertIn("18.04.2026 – 24.04.2026", alert)
        self.assertIn("разбор по факторам недоступны", alert)
        self.assertIn("не входят в дневное сравнение", report_text(report, "day"))

    def test_current_week_gap_and_healthy_revenue(self):
        report = example(date(2026, 4, 16))
        report["quality_checks"] = [{"date": "2026-04-15", "code": "sessions_present", "passed": False}]
        text = quality_text(report)
        self.assertIn("Текущая неделя", text)
        self.assertNotIn("Предыдущая неделя", text)
        self.assertNotIn("разбор по факторам недоступны", text)
        self.assertNotIn("не входят в дневное сравнение", report_text(report, "day"))

    def test_schedule_at_custom_minute(self):
        with patch.dict(os.environ, {"PRIME_SEND_TIME":"10:27", "PRIME_AUTO_SEND":"True"}):
            self.assertFalse(jobs.due(datetime(2026,12,19,10,26,52)))
            self.assertEqual(jobs.poll_wait(datetime(2026,12,19,10,26,52)), 8)
            self.assertTrue(jobs.due(datetime(2026,12,19,10,27)))
            self.assertIn("10:27",menu.menu(None)[0])
            self.assertIn("10:27",menu.schedule(None)[0])
        for bad in ("25:15","9:00","10:72","zero"):
            with patch.dict(os.environ, {"PRIME_SEND_TIME":bad}):
                self.assertRaises(ValueError, jobs.send_time)

    def test_manual_only_keeps_queue(self):
        with patch.dict(os.environ, {"PRIME_AUTO_SEND":"False"}):
            self.assertFalse(jobs.due(datetime(2026,12,19,23,59)))
            self.assertIn("выключена",menu.schedule(None)[0])
            self.assertNotIn("resume",str(menu.schedule(None)[1]))
            self.assertIn("запросу",menu.menu(None)[0])
            menu.answer("day:2026-07-15", CHAT, None, self.send, Mock())
            self.assertEqual(jobs.progress(),(0,str(START)))

    def test_quick_dates(self):
        for d in ("2026-04-16","2026-07-15","2026-08-23"):
            self.assertIn("pick:"+d,str(menu.examples(None)))
        demo = {"2026-04-16":{}}
        edit = Mock()
        menu.answer("examples",CHAT,demo,self.send,edit)
        self.assertIn("pick:2026-04-16",str(edit.call_args))
        self.assertNotIn("pick:2026-07-15",str(edit.call_args))
        self.assertIn("01.07.2026",menu.choose(date(2026,7,15))[0])
        self.assertIn("недостаточно",menu.choose(date(2025,1,7))[0])
        jobs.cli.process_date.assert_not_called()

    def test_copy_history_once(self):
        from prime.bot_local import import_history
        self.morning(0)
        with TemporaryDirectory() as d:
            old = Path(d)
            (old/"data").mkdir()
            state.database_path().rename(old/"data/monitoring.sqlite")
            import_history(old)
            self.assertEqual(jobs.progress(),(1,"2026-03-02"))
            self.assertIsNone(self.morning(0))
            self.morning(1)
            import_history(old)
            self.assertEqual(jobs.progress(),(2,"2026-03-03"))

    def test_old_bot_is_running(self):
        from prime.bot_local import previous_lock
        with TemporaryDirectory() as d:
            root = Path(d)
            (root/"data").mkdir()
            (root/"data/telegram-poll-lock.sqlite").touch()
            with previous_lock(root):
                with self.assertRaisesRegex(ValueError,"Останови"):
                    with previous_lock(root):
                        self.fail("Вторая копия не должна работать")
            with previous_lock(root):
                pass

    def test_offline_preview(self):
        from prime.bot_local import read_examples, preview
        with patch.dict(os.environ, {"PRIME_ARCHIVE_DB":"", "PRIME_PREVIEW_DATE":"", "PRIME_PREVIEW_PERIOD":"week"}):
            with patch("builtins.print") as output:
                reports=read_examples()
                preview(reports)
            self.assertIn("42 000",str(output.call_args_list))
            jobs.cli.process_date.assert_not_called()
