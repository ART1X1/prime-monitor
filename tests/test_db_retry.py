"""Проверка подключения без сети и реальных задержек."""

from datetime import date
from unittest import FunctionTestCase, TestCase
from unittest.mock import Mock, call, patch

import psycopg
from sqlalchemy.exc import OperationalError

from prime import config, bot_jobs


def connect(outcomes):
    dialect = Mock(dbapi=psycopg)
    dialect.connect.side_effect = outcomes
    with patch.object(config.time, "sleep") as pause:
        result = config._connect_with_retry(dialect, None, [], {})
    return result, pause.call_args_list


def test_connection_recovers():
    err = psycopg.OperationalError
    result, pauses = connect([err("connection reset"), err("server closed the connection"), "ok"])
    assert result == "ok"
    assert pauses == [call(10), call(20)]


def test_permanent_failure():
    for message in ("password authentication failed", "certificate verify failed", "unknown error"):
        error = psycopg.OperationalError(message)
        with TestCase().assertRaises(psycopg.OperationalError):
            connect([error, "unexpected retry"])


def test_bot_stops_after_three_attempts():
    with patch.object(config, "connection_string", return_value="postgresql+psycopg://"):
        engine = config.get_engine()
    try:
        failure = psycopg.OperationalError("server closed the connection unexpectedly")
        with patch.object(engine.dialect, "connect", side_effect=failure) as driver, \
             patch.object(bot_jobs.cli, "run_report", side_effect=lambda *_: engine.connect()) as report, \
             patch.object(config.time, "sleep") as pause:
            with TestCase().assertRaises(OperationalError):
                bot_jobs.calculate(date(2026, 6, 10))
            assert driver.call_count == 3
            assert pause.call_args_list == [call(10), call(20)]
            assert report.call_count == 1
    finally:
        engine.dispose()


def load_tests(loader, tests, pattern):
    for test in (test_connection_recovers, test_permanent_failure, test_bot_stops_after_three_attempts):
        tests.addTest(FunctionTestCase(test))
    return tests
