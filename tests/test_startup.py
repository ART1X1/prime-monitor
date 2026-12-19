import logging
from pathlib import Path
from unittest.mock import patch

from prime.config import connection_string, load_settings
from prime.project_cli import doctor
from prime.project_logging import filter_secrets, safe_error


def test_private_course_file():
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as folder:
        path = Path(folder) / "course.env"
        path.write_text("PRIME_DSN=example-private\n", encoding="utf-8")
        with patch.dict("os.environ", {"PRIME_COURSE_ENV": str(path), "PRIME_DSN":""}, clear=True):
            assert connection_string(load_settings(Path(folder) / ".env")) == "example-private"


def test_doctor_hides_values():
    with patch.dict("os.environ", {"PRIME_DSN":"sample-secret", "PRIME_TELEGRAM_TOKEN":"fake-secret"}), patch("builtins.print") as output:
        doctor()
        assert "secret" not in str(output.call_args_list)


def test_log_hides_parameters():
    record = logging.LogRecord("check", 40, "", 1, "password=%s", ("sample-secret",), None)
    assert filter_secrets(record)
    assert "sample-secret" not in record.getMessage()
    assert "sample-secret" not in safe_error(ValueError("postgresql://test:sample-secret@localhost"))
    assert safe_error(ValueError("Ошибка даты")) == "Ошибка даты"


def load_tests(loader, tests, pattern):
    from unittest import FunctionTestCase
    for func in (test_private_course_file, test_doctor_hides_values, test_log_hides_parameters):
        tests.addTest(FunctionTestCase(func))
    return tests
