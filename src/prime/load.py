"""Загрузка платежей, подписок и сессий ПРАЙМ за выбранный период.

Сутки считаются по UTC: перед чтением сессия базы переключается
в этот пояс, а границы периода передаются как моменты ``00:00+00``.
Интервал полуоткрытый: ``момент >= начала`` и ``момент < конца``.
Повторный запуск заменяет в локальной базе ровно этот период и не
копит дубли.

Сырые сессии не выгружаются: в ``service_usage`` миллионы строк,
поэтому из базы приходит дневное число сессий, у которых конец
не раньше начала.

У подписки в учебной схеме нет своей колонки канала. ``channel`` —
это ``clients.acquisition_channel`` владельца. Так отток можно
резать по каналу привлечения, не размножая строки подписки.
"""

import argparse
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy.engine import RowMapping

from prime.config import get_engine, prepare_source

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "prime.sqlite"

PAYMENTS_SQL = text(
    """
    select payment_id,
           subscription_id,
           paid_at,
           amount,
           status
    from payments
    where paid_at >= :period_start
      and paid_at < :period_end
    """
)

# Подписка пересекает период, если началась до его конца и ещё не
# закончилась к его началу. Сюда попадают и те, что уже закончились,
# но на старте периода ещё действовали:
# started_at < начала и (ended_at is null или ended_at >= начала).
SUBSCRIPTIONS_SQL = text(
    """
    select s.subscription_id,
           s.started_at,
           s.ended_at,
           c.acquisition_channel as channel
    from subscriptions s
    left join clients c
      on c.client_id = s.owner_client_id
    where s.started_at < :period_end
      and (s.ended_at is null or s.ended_at >= :period_start)
    """
)

SESSIONS_SQL = text(
    """
    select (started_at at time zone 'UTC')::date as day,
           count(distinct usage_id)::bigint as valid_sessions
    from service_usage
    where started_at >= :period_start
      and started_at < :period_end
      and ended_at > started_at
    group by 1
    order by 1
    """
)

_SCHEMA = (
    """
    create table if not exists payments (
        payment_id text primary key,
        subscription_id text not null,
        paid_at text not null,
        amount text not null,
        status text not null
    )
    """,
    """
    create table if not exists subscriptions (
        subscription_id text primary key,
        started_at text not null,
        ended_at text,
        channel text
    )
    """,
    """
    create table if not exists sessions (
        day text primary key,
        valid_sessions integer not null
    )
    """,
)


def period_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """Вернуть UTC-полночь начала и исключительный конец периода."""
    if end <= start:
        raise ValueError("конец периода должен быть позже начала")
    return _utc_midnight(start), _utc_midnight(end)


def load_period(
    start: date,
    end: date,
    *,
    db_path: Path | None = None,
    engine: Engine | None = None,
) -> dict[str, int]:
    """Прочитать период из учебной базы и заменить его в локальном SQLite.

    ``end`` — начало следующих суток и в период не входит. Весь период
    записывается одной транзакцией: либо сменяются все выбранные дни,
    либо локальная база остаётся как была.
    """
    period_start, period_end = period_bounds(start, end)
    params = {"period_start": period_start, "period_end": period_end}
    source = engine if engine is not None else get_engine()
    payments, subscriptions, counted = _fetch(source, params)
    session_rows = _session_rows(start, end, counted)
    path = db_path if db_path is not None else DEFAULT_DB_PATH
    store_period(
        path,
        period_start,
        period_end,
        payments,
        subscriptions,
        session_rows,
    )
    return {
        "payments": len(payments),
        "subscriptions": len(subscriptions),
        "valid_sessions": sum(count for _, count in session_rows),
        "days": len(session_rows),
    }


def store_period(
    db_path: Path,
    period_start: datetime,
    period_end: datetime,
    payments: list[tuple[str, str, str, str, str]],
    subscriptions: list[tuple[str, str, str | None, str | None]],
    sessions: list[tuple[str, int]],
) -> None:
    """Заменить данные периода в одной транзакции SQLite."""
    start_text = _as_utc_text(period_start)
    end_text = _as_utc_text(period_end)
    start_day = period_start.astimezone(timezone.utc).date().isoformat()
    end_day = period_end.astimezone(timezone.utc).date().isoformat()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, isolation_level=None)
    try:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute("BEGIN")
        try:
            connection.execute(
                """
                delete from payments
                where paid_at >= ? and paid_at < ?
                """,
                (start_text, end_text),
            )
            connection.executemany(
                "delete from payments where payment_id = ?",
                [(row[0],) for row in payments],
            )
            connection.executemany(
                """
                insert into payments (
                    payment_id, subscription_id, paid_at, amount, status
                ) values (?, ?, ?, ?, ?)
                """,
                payments,
            )
            connection.execute(
                """
                delete from subscriptions
                where started_at < ?
                  and (ended_at is null or ended_at >= ?)
                """,
                (end_text, start_text),
            )
            connection.executemany(
                "delete from subscriptions where subscription_id = ?",
                [(row[0],) for row in subscriptions],
            )
            connection.executemany(
                """
                insert into subscriptions (
                    subscription_id, started_at, ended_at, channel
                ) values (?, ?, ?, ?)
                """,
                subscriptions,
            )
            connection.execute(
                "delete from sessions where day >= ? and day < ?",
                (start_day, end_day),
            )
            connection.executemany(
                """
                insert into sessions (day, valid_sessions)
                values (?, ?)
                """,
                sessions,
            )
        except Exception:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
    finally:
        connection.close()


def _fetch(
    engine: Engine,
    params: dict[str, datetime],
) -> tuple[
    list[tuple[str, str, str, str, str]],
    list[tuple[str, str, str | None, str | None]],
    dict[date, int],
]:
    try:
        with engine.connect() as conn:
            prepare_source(conn)
            payment_rows = conn.execute(PAYMENTS_SQL, params).mappings().all()
            subscription_rows = conn.execute(SUBSCRIPTIONS_SQL, params).mappings().all()
            session_rows = conn.execute(SESSIONS_SQL, params).mappings().all()
    except Exception as exc:
        raise _public_db_error(exc) from None

    payments = [_payment_row(row) for row in payment_rows]
    subscriptions = [_subscription_row(row) for row in subscription_rows]
    _require_unique([row[0] for row in payments], "платежей")
    _require_unique([row[0] for row in subscriptions], "подписок")
    counted = {_as_date(row["day"]): int(row["valid_sessions"]) for row in session_rows}
    return payments, subscriptions, counted


def _payment_row(row: RowMapping) -> tuple[str, str, str, str, str]:
    amount = row["amount"]
    if amount is None:
        raise ValueError("у платежа нет суммы")
    if isinstance(amount, Decimal):
        amount_text = format(
            amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "f",
        )
    else:
        amount_text = str(amount)
    return (
        str(row["payment_id"]),
        str(row["subscription_id"]),
        _as_utc_text(row["paid_at"]),
        amount_text,
        str(row["status"]),
    )


def _subscription_row(
    row: RowMapping,
) -> tuple[str, str, str | None, str | None]:
    channel = row["channel"]
    return (
        str(row["subscription_id"]),
        _as_utc_text(row["started_at"]),
        None if row["ended_at"] is None else _as_utc_text(row["ended_at"]),
        None if channel is None else str(channel),
    )


def _session_rows(
    start: date,
    end: date,
    counted: dict[date, int],
) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    day = start
    while day < end:
        rows.append((day.isoformat(), counted.get(day, 0)))
        day += timedelta(days=1)
    return rows


def _require_unique(ids: list[str], name: str) -> None:
    if len(ids) != len(set(ids)):
        raise RuntimeError(f"Запрос {name} вернул повторяющиеся id.")


def _public_db_error(exc: Exception) -> RuntimeError:
    message = str(exc).lower()
    code = getattr(getattr(exc, "orig", exc), "sqlstate", None)
    if code in {"28P01", "28000"} or "authentication failed" in message:
        reason = "База отклонила авторизацию. Проверьте PRIME_DSN."
    elif "timeout" in message or "timed out" in message or code == "57014":
        reason = "Истекло время ожидания ответа учебной базы."
    elif "closed" in message or "reset" in message or (code or "").startswith("08"):
        reason = "Соединение с учебной базой прервалось."
    else:
        reason = "Не удалось прочитать учебную базу. Проверьте доступ и схему."
    return RuntimeError(reason)


def _utc_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _as_utc_text(value: datetime) -> str:
    if not isinstance(value, datetime):
        raise TypeError("ожидался момент времени")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _as_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value


def _parse_day(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "день задаётся как YYYY-MM-DD"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Загрузить платежи, подписки и дневные сессии ПРАЙМ "
            "за полуоткрытый период UTC."
        )
    )
    parser.add_argument(
        "--start",
        required=True,
        type=_parse_day,
        help="первый день периода, UTC, YYYY-MM-DD",
    )
    parser.add_argument(
        "--end",
        type=_parse_day,
        help="начало следующих суток после периода, UTC; по умолчанию следующий день",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="файл SQLite, по умолчанию data/prime.sqlite",
    )
    args = parser.parse_args(argv)
    end = args.end if args.end is not None else args.start + timedelta(days=1)
    result = load_period(args.start, end, db_path=args.db)
    print(f"payments={result['payments']}")
    print(f"subscriptions={result['subscriptions']}")
    print(f"valid_sessions={result['valid_sessions']}")
    print(f"days={result['days']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
