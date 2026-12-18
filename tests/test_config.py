import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from prime.config import get_engine, load_settings


class TestConfig(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env_file = Path(folder.name) / ".env"
        self.env_file.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_defaults(self):
        settings = load_settings(self.env_file)
        self.assertEqual(settings.replay_start, date(2025, 1, 7))
        self.assertEqual(settings.replay_end, date(2026, 8, 31))
        self.assertEqual(settings.state_db, Path("data/monitoring.sqlite"))
        self.assertEqual(settings.log_path, Path("logs/prime-monitor.log"))
        self.assertEqual(settings.timezone, "UTC")
        self.assertIsNone(settings.dsn)

    def test_read_env_file(self):
        self.env_file.write_text(
            "PRIME_REPLAY_START=2026-01-01\nPRIME_STATE_DB=custom/state.sqlite\n"
            "PRIME_LOG_LEVEL=warning\nPRIME_HTTP_TIMEOUT=4.5\nPRIME_HTTP_RETRIES=3\n",
            encoding="utf-8",
        )
        settings = load_settings(self.env_file)
        self.assertEqual(settings.replay_start, date(2026, 1, 1))
        self.assertEqual(settings.state_db, Path("custom/state.sqlite"))
        self.assertEqual(settings.log_level, "WARNING")
        self.assertEqual(settings.http_timeout, 4.5)
        self.assertEqual(settings.http_retries, 3)

    def test_environment_priority(self):
        self.env_file.write_text("PRIME_REPLAY_START=2026-01-01\n", encoding="utf-8")
        os.environ["PRIME_REPLAY_START"] = "2026-02-01"
        self.assertEqual(load_settings(self.env_file).replay_start, date(2026, 2, 1))

    def test_secrets_not_in_repr(self):
        os.environ["PRIME_DSN"] = "private-dsn"
        os.environ["PRIME_TELEGRAM_TOKEN"] = "private-token"
        settings = load_settings(self.env_file)
        self.assertEqual(settings.telegram_token, "private-token")
        self.assertNotIn("private-dsn", repr(settings))
        self.assertNotIn("private-token", repr(settings))

    def test_invalid_settings(self):
        cases = {
            "PRIME_REPLAY_START": "2026-02-30",
            "PRIME_REPLAY_END": "2024-01-01",
            "PRIME_LOG_LEVEL": "INVALID",
            "PRIME_TIMEZONE": "Europe/Moscow",
            "PRIME_HTTP_TIMEOUT": "nan",
            "PRIME_HTTP_RETRIES": "-1",
        }
        for name, value in cases.items():
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(ValueError):
                    load_settings(self.env_file)

    def test_missing_dsn(self):
        with patch("prime.config.find_dotenv", return_value=str(self.env_file)):
            with self.assertRaisesRegex(RuntimeError, "PRIME_DSN"):
                get_engine()


if __name__ == "__main__":
    unittest.main()
