"""Инфляция без сети: выпуск к дате отчёта и сбой API."""

import io
import logging
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from prime.inflation import (
    InflationError,
    enough_payment_history,
    latest_published,
    load_inflation,
    parse_inflation,
    publication_date,
)


def _sheet(rows: list[tuple[str, str, str, str]]) -> bytes:
    body = [
        "<x:worksheet xmlns:x="
        '"http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<x:sheetData>"
    ]
    for index, row in enumerate(rows, start=1):
        body.append(f'<x:row r="{index}">')
        for column, value in zip("ABCD", row):
            if column == "A" or index == 1:
                body.append(
                    f'<x:c r="{column}{index}" t="inlineStr"><x:is><x:t>'
                    f"{escape(value)}</x:t></x:is></x:c>"
                )
            else:
                body.append(f'<x:c r="{column}{index}" t="n"><x:v>{escape(value)}</x:v></x:c>')
        body.append("</x:row>")
    body.append("</x:sheetData></x:worksheet>")
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as book:
        book.writestr("xl/worksheets/sheet1.xml", "".join(body))
    return blob.getvalue()


BOOK = _sheet(
    [
        ("Дата", "Ключевая ставка, % годовых", "Инфляция, % г/г", "Цель по инфляции"),
        ("05.2026", "15.00", "5.86", "4.00"),
        ("04.2026", "15.50", "5.58", "4.00"),
        ("03.2026", "16.00", "6.00", "4.00"),
    ]
)


class InflationRulesTest(unittest.TestCase):
    def test_release_is_the_one_published_by_the_report_date(self) -> None:
        rows = parse_inflation(BOOK)
        self.assertEqual(publication_date(date(2026, 5, 1)), date(2026, 6, 15))
        chosen = latest_published(rows, date(2026, 6, 10))
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.month, date(2026, 4, 1))
        self.assertEqual(chosen.yoy_percent, Decimal("5.58"))
        self.assertEqual(chosen.published_on, date(2026, 5, 15))

    def test_may_release_arrives_on_15_june(self) -> None:
        chosen = latest_published(parse_inflation(BOOK), date(2026, 6, 15))
        self.assertEqual(chosen.month, date(2026, 5, 1))

    def test_short_history_keeps_inflation_as_a_reference(self) -> None:
        early = _sheet(
            [
                ("Дата", "Ключевая ставка, % годовых", "Инфляция, % г/г", "Цель по инфляции"),
                ("05.2025", "15.00", "5.86", "4.00"),
                ("04.2025", "15.50", "5.58", "4.00"),
            ]
        )
        self.assertFalse(enough_payment_history(date(2025, 6, 9)))
        report = load_inflation(date(2025, 6, 10), get=lambda url, timeout: early, attempts=1)
        self.assertTrue(report.available)
        self.assertEqual(report.data_day, date(2025, 6, 9))
        self.assertEqual(report.role, "reference")
        self.assertIn("справк", report.note)
        self.assertEqual(report.release.month, date(2025, 4, 1))

    def test_full_year_of_payments_allows_comparison(self) -> None:
        self.assertTrue(enough_payment_history(date(2026, 6, 9)))
        report = load_inflation(date(2026, 6, 10), get=lambda url, timeout: BOOK, attempts=1)
        self.assertEqual(report.role, "comparison")
        self.assertEqual(report.release.month, date(2026, 4, 1))

    def test_api_failure_is_logged_and_does_not_raise(self) -> None:
        def broken(url, timeout):
            raise TimeoutError("timed out")

        handler = logging.Handler()
        messages = []
        handler.emit = lambda record: messages.append(record.getMessage())
        logger = logging.getLogger("prime.inflation")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            report = load_inflation(
                date(2026, 6, 10),
                get=broken,
                attempts=2,
                pause=lambda seconds: None,
            )
        finally:
            logger.removeHandler(handler)
        self.assertFalse(report.available)
        self.assertEqual(report.role, "unavailable")
        self.assertEqual(report.note, "Внешние данные не получены.")
        self.assertTrue(any("TimeoutError" in message for message in messages))
        self.assertTrue(all("password" not in message.lower() for message in messages))

    def test_second_attempt_is_enough(self) -> None:
        calls = {"n": 0}

        def flaky(url, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("reset")
            return BOOK

        report = load_inflation(
            date(2026, 6, 10),
            get=flaky,
            attempts=3,
            pause=lambda seconds: None,
        )
        self.assertTrue(report.available)
        self.assertEqual(calls["n"], 2)

    def test_bad_file_is_an_inflation_error(self) -> None:
        with self.assertRaises(InflationError):
            parse_inflation(b"not a workbook")


if __name__ == "__main__":
    unittest.main()
