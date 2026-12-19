"""Настройки мониторинга и подключение к учебной базе ПРАЙМ."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import dotenv_values, find_dotenv

if TYPE_CHECKING:
    from sqlalchemy import Engine


DEFAULT_REPLAY_START = date(2025, 1, 7)
DEFAULT_REPLAY_END = date(2026, 8, 31)


@dataclass(frozen=True)
class Settings:
    dsn: str | None = field(default=None, repr=False)
    db_schema: str = "prime"
    state_db: Path = Path("data/monitoring.sqlite")
    log_path: Path = Path("logs/prime-monitor.log")
    log_level: str = "INFO"
    replay_start: date = DEFAULT_REPLAY_START
    replay_end: date = DEFAULT_REPLAY_END
    timezone: str = "UTC"
    telegram_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = field(default=None, repr=False)
    http_timeout: float = 10.0
    http_retries: int = 2
    course_env: str | None = field(default=None, repr=False)
    alert_weeks: int = 4
    alert_multiplier: Decimal = Decimal("3")


def load_settings(env_file: str | Path | None = None) -> Settings:
    """Читает .env и переменные окружения; окружение имеет приоритет."""
    path = env_file if env_file is not None else find_dotenv(usecwd=True)
    values = dotenv_values(path, interpolate=False) if path else {}
    values.update(os.environ)

    def optional(name):
        value = values.get(name)
        if value is None:
            return None
        return value.strip() or None

    def required_or_default(name, default):
        value = optional(name)
        return default if value is None else value

    def read_date(name, default):
        value = required_or_default(name, default.isoformat())
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
            return parsed
        except ValueError:
            raise ValueError(f"{name}: ожидается дата YYYY-MM-DD") from None

    start = read_date("PRIME_REPLAY_START", DEFAULT_REPLAY_START)
    end = read_date("PRIME_REPLAY_END", DEFAULT_REPLAY_END)
    if start > end:
        raise ValueError("PRIME_REPLAY_START не может быть позже PRIME_REPLAY_END")

    level = required_or_default("PRIME_LOG_LEVEL", "INFO").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("PRIME_LOG_LEVEL: неизвестный уровень логирования")

    timezone = required_or_default("PRIME_TIMEZONE", "UTC").upper()
    if timezone != "UTC":
        raise ValueError("PRIME_TIMEZONE: текущая реализация поддерживает только UTC")

    try:
        timeout = float(required_or_default("PRIME_HTTP_TIMEOUT", "10"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("PRIME_HTTP_TIMEOUT: ожидается положительное число") from None

    try:
        retries = int(required_or_default("PRIME_HTTP_RETRIES", "2"))
        if retries < 0:
            raise ValueError
    except ValueError:
        raise ValueError("PRIME_HTTP_RETRIES: ожидается целое неотрицательное число") from None

    schema = required_or_default("PRIME_DB_SCHEMA", "prime")
    if not schema.isidentifier() or len(schema.encode()) > 63:
        raise ValueError("PRIME_DB_SCHEMA ожидает одно имя схемы, например prime")

    try:
        weeks = int(required_or_default("PRIME_ALERT_WEEKS", "4"))
        if weeks < 3:
            raise ValueError
    except ValueError:
        raise ValueError("PRIME_ALERT_WEEKS должно быть целым числом от 3") from None

    try:
        multiplier = Decimal(required_or_default("PRIME_ALERT_MULTIPLIER", "3"))
        if not multiplier.is_finite() or multiplier <= 1:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("PRIME_ALERT_MULTIPLIER должно быть числом больше 1") from None

    return Settings(
        dsn=optional("PRIME_DSN"),
        course_env=optional("PRIME_COURSE_ENV"),
        db_schema=schema,
        alert_weeks=weeks,
        alert_multiplier=multiplier,
        state_db=Path(required_or_default("PRIME_STATE_DB", "data/monitoring.sqlite")).expanduser(),
        log_path=Path(required_or_default("PRIME_LOG_PATH", "logs/prime-monitor.log")).expanduser(),
        log_level=level,
        replay_start=start,
        replay_end=end,
        timezone=timezone,
        telegram_token=optional("PRIME_TELEGRAM_TOKEN"),
        telegram_chat_id=optional("PRIME_TELEGRAM_CHAT_ID"),
        http_timeout=timeout,
        http_retries=retries,
    )


def connection_string(settings):
    if settings.dsn and "ЛОГИН" not in settings.dsn:
        return settings.dsn
    if settings.course_env:
        path = Path(settings.course_env).expanduser()
        if path.is_file():
            value = dotenv_values(path, interpolate=False).get("PRIME_DSN")
            if value and "ЛОГИН" not in value:
                return value.strip()
    return None


def get_engine() -> Engine:
    """Возвращает движок SQLAlchemy. Подключение необходимо только для загрузки данных."""
    settings = load_settings()
    dsn = connection_string(settings)
    if not dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    from sqlalchemy import create_engine

    return create_engine(dsn, hide_parameters=True, pool_pre_ping=True)


def prepare_source(connection):
    """Для текущей транзакции выбираем UTC и схему учебной базы."""
    from sqlalchemy import text

    settings = load_settings()
    statement = text("""
        SELECT pg_catalog.set_config('TimeZone', 'UTC', true),
               pg_catalog.set_config('search_path',
                   'pg_catalog, ' || pg_catalog.quote_ident(:schema) || ', pg_temp', true)
    """)
    connection.execute(statement, {"schema": settings.db_schema})
