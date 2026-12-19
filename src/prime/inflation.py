"""Инфляция Росстата через выгрузку Банка России.

Для утреннего отчёта за дату D учитываем выпуски по D−1 включительно.
Дата выхода берётся из календаря публикаций. Для сравнения проверяем,
могли ли в базе накопиться два полных месяца с разницей в год.
Фактическую полноту платежей за оба месяца проверяет inflation_analysis.
"""

import argparse
import io
import json
import logging
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

from prime.config import load_settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOG_PATH = PROJECT_ROOT / "data" / "prime.log"
FIRST_PAYMENT_DAY = date(2025, 1, 6)
CBR_INFLATION_URL = "https://www.cbr.ru/Queries/UniDbQuery/DownloadExcel/132934"
RELEASES_PATH = Path(__file__).with_name("cpi_releases.json")
NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

logger = logging.getLogger("prime.inflation")


@dataclass(frozen=True)
class Release:
    month: date
    yoy_percent: Decimal
    published_on: date


@dataclass(frozen=True)
class InflationReport:
    report_date: date
    data_day: date
    available: bool
    release: Release | None
    role: str
    note: str

    def as_rows(self) -> list[dict]:
        if self.release is None:
            return []
        return [_release_row(self.release)]


class InflationError(Exception):
    """Запрос или разбор ответа Банка России не удался."""


def load_inflation(
    report_date: date,
    *,
    get=None,
    attempts: int | None = None,
    timeout: float | None = None,
    pause=time.sleep,
    publications: dict[str, str] | None = None,
) -> InflationReport:
    """Последний выпуск, известный до начала дня отчёта."""
    if attempts is None or timeout is None:
        settings = load_settings()
        if attempts is None:
            attempts = 1 + settings.http_retries
        if timeout is None:
            timeout = settings.http_timeout
    data_day = report_date - timedelta(days=1)
    try:
        body = _fetch(data_day, get=get, attempts=attempts, timeout=timeout, pause=pause)
        rows = parse_inflation(body, publications, through=data_day)
        chosen = latest_published(rows, data_day)
    except InflationError as exc:
        logger.error("Инфляция не получена: %s", exc)
        return InflationReport(
            report_date=report_date,
            data_day=data_day,
            available=False,
            release=None,
            role="unavailable",
            note="Внешние данные не получены.",
        )
    if chosen is None:
        return InflationReport(
            report_date=report_date,
            data_day=data_day,
            available=True,
            release=None,
            role="reference",
            note="В выгрузке нет выпуска с подтверждённой датой до дня отчёта.",
        )
    if enough_payment_history(chosen.month):
        role = "comparison"
        current = chosen.month.strftime("%m.%Y")
        previous = _year_earlier(chosen.month).strftime("%m.%Y")
        note = f"Для сравнения нужны полные данные о платежах за {current} и {previous}."
    else:
        role = "reference"
        note = "За тот же месяц годом ранее нет полной истории платежей. Годовая инфляция указана для справки."
    return InflationReport(
        report_date=report_date,
        data_day=data_day,
        available=True,
        release=chosen,
        role=role,
        note=note,
    )


def enough_payment_history(data_day: date) -> bool:
    """Есть ли в учебной базе начало такого же месяца годом ранее?"""
    month_start = data_day.replace(day=1)
    return _year_earlier(month_start) >= FIRST_PAYMENT_DAY


def _read_dates(raw):
    if not isinstance(raw, dict) or not raw:
        raise InflationError("нет дат публикации инфляции")

    dates = {}
    for label, published in raw.items():
        try:
            month = date.fromisoformat(f"{label}-01")
            day = date.fromisoformat(published)
        except (TypeError, ValueError) as exc:
            raise InflationError("неверная дата в календаре публикаций") from exc

        if day.replace(day=1) <= month:
            raise InflationError("дата публикации должна быть после месяца расчёта")
        dates[month] = day
    return dates


def load_publication_dates(path: Path = RELEASES_PATH) -> dict[date, date]:
    """Даты выхода месячных выпусков из локального календаря."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InflationError("не удалось прочитать календарь публикаций") from exc
    return _read_dates(raw)


def latest_published(rows: list[Release], report_date: date) -> Release | None:
    """Последний выпуск на указанную дату включительно. Утром передаём вчерашний день."""
    known = [row for row in rows if row.published_on <= report_date]
    if not known:
        return None
    return max(known, key=lambda row: row.month)


def parse_inflation(
    blob: bytes,
    publications: dict[str, str] | None = None,
    *,
    through: date | None = None,
) -> list[Release]:
    """Прочитать колонку «Инфляция, % г/г» из книги Банка России."""
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as book:
            sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, TypeError, OSError, RuntimeError) as exc:
        raise InflationError("ответ Банка России не разобран") from exc

    table = []
    for row in sheet.findall("x:sheetData/x:row", NS):
        cells = {}
        for cell in row.findall("x:c", NS):
            ref = cell.get("r") or ""
            column = "".join(char for char in ref if char.isalpha())
            cells[column] = _cell_text(cell)
        table.append(cells)
    if not table:
        raise InflationError("в книге инфляции нет строк")

    header = table[0]
    date_column = _column_named(header, "Дата")
    value_column = _column_named(header, "Инфляция, % г/г")
    known = load_publication_dates() if publications is None else _read_dates(publications)
    if through is not None:
        known = {month: day for month, day in known.items() if day <= through}

    releases = []
    for cells in table[1:]:
        label = cells.get(date_column, "")
        raw_value = cells.get(value_column, "")
        month = _month_label(label.strip())
        if month not in known:
            continue

        try:
            rate = Decimal(raw_value.strip().replace(",", "."))
        except InvalidOperation as exc:
            raise InflationError("не удалось прочитать значение инфляции") from exc
        if not rate.is_finite() or rate <= -100:
            raise InflationError("некорректное значение инфляции")

        releases.append(Release(month=month, yoy_percent=rate, published_on=known[month]))

    if through is not None and known:
        latest_month = max(known)
        if not any(row.month == latest_month for row in releases):
            raise InflationError("в выгрузке нет последнего выпуска из календаря")
    return releases


def as_inflation_rows(value) -> list[dict]:
    """Строки, которые принимает inflation_analysis."""
    if value is None:
        return []
    if hasattr(value, "as_rows"):
        return value.as_rows()
    if hasattr(value, "published_on"):
        return [_release_row(value)]
    if isinstance(value, dict):
        return [value]
    rows = []
    for item in value:
        if isinstance(item, dict):
            rows.append(item)
        elif hasattr(item, "published_on"):
            rows.append(_release_row(item))
    return rows


def _release_row(release: Release) -> dict:
    return {
        "month": release.month.strftime("%Y-%m"),
        "inflation_pct": format(release.yoy_percent, "f"),
        "published_at": release.published_on.isoformat(),
    }


def _fetch(report_date: date, *, get, attempts: int, timeout: float, pause) -> bytes:
    start = date(report_date.year - 1, 1, 1)
    url = (
        f"{CBR_INFLATION_URL}?FromDate={start.month:02d}/{start.day:02d}/{start.year}"
        f"&ToDate={report_date.month:02d}/{report_date.day:02d}/{report_date.year}"
        "&posted=False"
    )
    reader = _http_get if get is None else get
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return reader(url, timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            logger.warning(
                "Попытка %s из %s не удалась: %s",
                attempt,
                attempts,
                exc.__class__.__name__,
            )
            if attempt < attempts:
                pause(1)
    raise InflationError("Банк России не ответил") from last_error


def _http_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "prime-monitor"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _cell_text(cell: ET.Element) -> str:
    if cell.get("t") == "inlineStr":
        node = cell.find("x:is/x:t", NS)
        return "" if node is None or node.text is None else node.text.strip()
    node = cell.find("x:v", NS)
    return "" if node is None or node.text is None else node.text.strip()


def _column_named(header: dict[str, str], title: str) -> str:
    for column, name in header.items():
        if name == title:
            return column
    raise InflationError("в книге нет колонки инфляции")


def _month_label(label: str) -> date | None:
    parts = label.split(".")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    month = int(parts[0])
    year = int(parts[1])
    if not 1 <= month <= 12 or not 1 <= year <= 9999:
        return None
    return date(year, month, 1)


def _year_earlier(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def _parse_day(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("день задаётся как YYYY-MM-DD") from exc


def configure_log(path: Path = LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if any(isinstance(handler, logging.FileHandler) for handler in logger.handlers):
        return
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Инфляция Росстата на историческую дату отчёта."
    )
    parser.add_argument("--date", required=True, type=_parse_day, help="дата отчёта, UTC")
    args = parser.parse_args(argv)
    configure_log()
    report = load_inflation(args.date)
    print(f"report_date={report.report_date.isoformat()}")
    print(f"data_day={report.data_day.isoformat()}")
    if not report.available:
        print("inflation=не получена")
    elif report.release is None:
        print("inflation=нет подтверждённого выпуска")
    else:
        release = report.release
        print(
            "inflation="
            f"{release.yoy_percent}% г/г"
            f" month={release.month.strftime('%m.%Y')}"
            f" published_on={release.published_on.isoformat()}"
        )
    print(f"role={report.role}")
    print(report.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
