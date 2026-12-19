"""Проверяем настройки без доступа к PostgreSQL и Telegram."""
import os
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from prime.anomalies import DayFacts, MemoryStore, comparable_days, evaluate
from prime.config import load_settings, prepare_source
from prime.inflation import load_inflation


class DataSettingsTest(unittest.TestCase):
    def setUp(self):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("PRIME_")}
        self.enterContext(patch.dict(os.environ, clean_env, clear=True))
        self.enterContext(patch("prime.config.find_dotenv", return_value=""))

    def test_defaults(self):
        settings = load_settings()
        self.assertEqual(settings.db_schema, "prime")
        self.assertEqual(settings.alert_weeks, 4)
        self.assertEqual(settings.alert_multiplier, 3)

    def test_invalid_settings(self):
        for key, value in [("PRIME_ALERT_MULTIPLIER", "nan"),
                           ("PRIME_ALERT_MULTIPLIER", "1"),
                           ("PRIME_ALERT_WEEKS", "2"),
                           ("PRIME_DB_SCHEMA", "a,b")]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                with self.assertRaises(ValueError):
                    load_settings()

    def test_schema_parameter(self):
        os.environ["PRIME_DB_SCHEMA"] = "other_course"
        conn = Mock()
        prepare_source(conn)
        sql, params = conn.execute.call_args.args
        self.assertIn("search_path", str(sql))
        self.assertIn("quote_ident(:schema)", str(sql))
        self.assertNotIn("other_course", str(sql))
        self.assertEqual(params["schema"], "other_course")

    def test_week_count(self):
        os.environ["PRIME_ALERT_WEEKS"] = "5"
        self.assertEqual(len(comparable_days(date(2026, 8, 22))), 5)

    def test_multiplier_for_three_rules(self):
        day = date(2026, 8, 22)
        history = [DayFacts(100, 100, 5, Decimal("600"))] * 4
        facts = DayFacts(300, 100, 15, Decimal("200"))
        self.assertEqual(evaluate(day, facts, history, True, MemoryStore()), [])
        os.environ["PRIME_ALERT_MULTIPLIER"] = "2.5"
        self.assertEqual(len(evaluate(day, facts, history, True, MemoryStore())), 3)

    def test_cbr_settings(self):
        os.environ["PRIME_HTTP_TIMEOUT"] = "4.5"
        os.environ["PRIME_HTTP_RETRIES"] = "1"
        fetch = Mock(side_effect=TimeoutError)
        with self.assertLogs("prime.inflation", level="WARNING"):
            result = load_inflation(date(2026, 4, 25), get=fetch, pause=lambda _: None)
        self.assertFalse(result.available)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args.args[1], 4.5)
