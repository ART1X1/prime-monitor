import argparse
import logging
import json
from pathlib import Path
from datetime import date, timedelta

from .config import load_settings
from .business_report import build_business_report
from .factor_analysis import calculate_factor_analysis
from .project_state import (
    ReplayBusyError,
    fail_run,
    finish_run,
    complete_replay,
    recover_interrupted_replays,
    replay_lock,
    next_unprocessed_date,
    start_run,
    save_factor_analysis,
    save_business_report,
)
from .report_periods import get_report_periods
from .project_logging import setup_logging

logger = logging.getLogger("prime_monitor")


def parse_date(value):
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Дата должна быть в формате YYYY-MM-DD"
        ) from exc


def format_period(periods):
    return (
        f"report_date={periods['report_date']}\n"
        f"current={periods['current_start']}..{periods['current_end']}\n"
        f"previous={periods['previous_start']}..{periods['previous_end']}"
    )


def process_date(report_date, period):
    current_start, current_end, previous_start, previous_end = get_report_periods(report_date, period)
    periods = dict(report_date=report_date, current_start=current_start, current_end=current_end, previous_start=previous_start, previous_end=previous_end)
    logger.info("Processing date=%s period=%s", report_date, period)
    print(format_period(periods))
    return periods


def run_report(report_date, period):
    run_id = start_run("report", report_date)

    try:
        result = process_date(report_date, period)
        finish_run(run_id, factor_result=result.get("factor_analysis"),
                       business_result=result.get("business_report"))
        logger.info("Run %s completed", run_id)
        return result

    except Exception as exc:
        fail_run(run_id, exc)
        logger.exception("Run %s failed", run_id)
        raise


def run_replay(start_date, end_date):
    if start_date > end_date:
        raise ValueError("Дата начала не может быть позже даты окончания")
    with replay_lock():
        interrupted = recover_interrupted_replays()
        if interrupted:
            logger.warning("Recovered %s interrupted replay run(s)", interrupted)

        report_date = next_unprocessed_date(start_date, end_date)
        if report_date is None:
            logger.info("Replay complete: no unprocessed dates in %s..%s", start_date, end_date)
            print("Все даты в заданном диапазоне уже обработаны.")
            return None

        run_id = start_run("replay", report_date)
        try:
            result = process_date(report_date, "day")
            complete_replay(run_id, report_date, factor_result=result.get("factor_analysis"),
                       business_result=result.get("business_report"))
        except Exception as exc:
            fail_run(run_id, exc)
            logger.exception("Run %s failed", run_id)
            raise

        logger.info("Run %s completed", run_id)
        return report_date


def run_backfill(start_date, end_date, period):
    if start_date > end_date:
        raise ValueError("Дата начала не может быть позже даты окончания")

    current_date = start_date

    while current_date <= end_date:
        run_id = start_run("backfill", current_date)

        try:
            result = process_date(current_date, period)
            finish_run(run_id, factor_result=result.get("factor_analysis"),
                       business_result=result.get("business_report"))
            logger.info("Run %s completed", run_id)

        except Exception as exc:
            fail_run(run_id, exc)
            logger.exception("Run %s failed", run_id)
            raise

        current_date += timedelta(days=1)


def build_parser(settings=None):
    parser = argparse.ArgumentParser(
        prog="prime",
        description="Система мониторинга ПРАЙМ",
    )

    if settings is None:
        try:
            settings = load_settings()
        except ValueError as exc:
            parser.error(str(exc))

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )

    report_parser = subparsers.add_parser(
        "report",
        help="Сформировать отчет за выбранную дату",
    )
    report_parser.add_argument(
        "--date",
        type=parse_date,
        required=True,
    )
    report_parser.add_argument(
        "--period",
        choices=["day", "week"],
        default="day",
    )

    replay_parser = subparsers.add_parser(
        "replay",
        help="Обработать следующий необработанный день",
    )
    replay_parser.add_argument(
        "--start",
        type=parse_date,
        default=settings.replay_start,
    )
    replay_parser.add_argument(
        "--end",
        type=parse_date,
        default=settings.replay_end,
    )

    backfill_parser = subparsers.add_parser(
        "backfill",
        help="Пересчитать выбранный период",
    )
    backfill_parser.add_argument(
        "--start",
        type=parse_date,
        required=True,
    )
    backfill_parser.add_argument(
        "--end",
        type=parse_date,
        required=True,
    )
    backfill_parser.add_argument(
        "--period",
        choices=["day", "week"],
        default="day",
    )

    factor_parser = subparsers.add_parser(
        "factor", help="Факторный анализ по переданным недельным агрегатам",
    )
    factor_parser.add_argument("--date", type=parse_date, required=True)
    factor_parser.add_argument("--input", type=Path, required=True)
    factor_parser.add_argument("--save", action="store_true",
                               help="Сохранить результат в локальной SQLite")

    analytics_parser = subparsers.add_parser(
        "analytics", help="Бизнес-метрики по переданным дневным агрегатам",
    )
    analytics_parser.add_argument("--date", type=parse_date, required=True)
    source = analytics_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path)
    source.add_argument("--live", action="store_true")
    analytics_parser.add_argument("--confirmed", action="store_true", help="Полнота выгрузки подтверждена внешней проверкой")
    analytics_parser.add_argument("--save", action="store_true",
                                  help="Сохранить офлайн-расчёт в локальной SQLite")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    setup_logging()

    if args.command == "analytics":
        try:
            if args.live:
                from .live_source import load_live_report
                result = load_live_report(args.date, confirmed=args.confirmed)
            else:
                if args.confirmed:
                    parser.error("--confirmed применяется только с --live")
                data = json.loads(args.input.read_text(encoding="utf-8-sig"))
                result = build_business_report(args.date, data["days"], data.get("inflation_rows"))
                result["source"] = "offline_input"
                result["factor_analysis"]["source"] = "offline_input"
            if args.save:
                save_business_report(result)
                logger.info("Business report saved date=%s", args.date)
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"Ошибка входных данных бизнес-отчёта: {exc}")
        return

    if args.command == "factor":
        try:
            data = json.loads(args.input.read_text(encoding="utf-8-sig"))
            result = calculate_factor_analysis(args.date, data["previous"], data["current"])
            result["source"] = "offline_input"
            if args.save:
                save_factor_analysis(result)
                logger.info("Factor analysis saved date=%s status=%s", args.date, result["status"])
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"Ошибка входных данных факторного анализа: {exc}")
        return

    if args.command == "report":
        run_report(args.date, args.period)
        return

    if args.command == "replay":
        try:
            run_replay(args.start, args.end)
        except ReplayBusyError as exc:
            logger.error("%s", exc)
            parser.exit(1, f"{exc}\n")
        return

    if args.command == "backfill":
        run_backfill(
            args.start,
            args.end,
            args.period,
        )


if __name__ == "__main__":
    main()
