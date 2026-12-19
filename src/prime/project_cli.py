import argparse
import logging
from time import perf_counter
import json
import os
from importlib.util import find_spec
from pathlib import Path
from datetime import date, timedelta

from .config import load_settings, connection_string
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
from .project_logging import log_checks, log_saved, setup_logging, safe_error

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


def process_date(report_date, period, input_path=None):
    from .live_source import load_live_report
    from .anomalies import run_report as check_anomalies, MemoryStore

    current_start, current_end, previous_start, previous_end = get_report_periods(report_date, period)
    periods = dict(report_date=report_date, current_start=current_start, current_end=current_end,
                   previous_start=previous_start, previous_end=previous_end)
    logger.info("Processing date=%s period=%s", report_date, period)
    print(format_period(periods))
    if input_path is not None:
        data = json.loads(Path(input_path).read_text(encoding="utf-8-sig"))
        logger.info("Отчёт %s. Из файла загружено дневных строк %d", report_date, len(data["days"]))
        report = build_business_report(report_date, data["days"], data.get("inflation_rows"))
        report["source"] = report["factor_analysis"]["source"] = "offline_input"
        # Для агрегатов локального файла доступны проверки самих агрегатов,
        # но без исходных транзакций не проверяем аномалии реальной базы.
        report["quality_checks"] = []
        for part in report["comparisons"]["week"].values():
            quality = part["quality"]
            start = date.fromisoformat(part["period_start"])
            end = date.fromisoformat(part["period_end"])
            for offset in range((end - start).days + 1):
                d = (start + timedelta(days=offset)).isoformat()
                for code, key, reason in (
                    ("offline_calendar", "missing_or_duplicate_dates", "Пропуск или дубликат дня"),
                    ("offline_payments", "invalid_payment_dates", "Непроверенный или некорректный платёжный агрегат"),
                    ("offline_subscriptions", "invalid_subscription_dates", "Непроверенный или некорректный остаток подписок"),
                ):
                    passed = d not in quality[key] and d not in quality["missing_or_duplicate_dates"]
                    report["quality_checks"].append(dict(date=d, code=code, passed=passed,
                        detail="Проверка агрегата пройдена" if passed else reason))
        report["anomaly_events"] = []
        report["anomaly_status"] = "offline_unavailable"
    else:
        report = load_live_report(report_date)
        store = MemoryStore()
        current = report["comparisons"]["day"]["current"]["quality"]
        started = perf_counter()
        outcome = check_anomalies(report_date, store,
                                  quality_ok=current["payments_ok"],
                                  subscriptions_ok=current["subscriptions_ok"])
        logger.info("Отчёт %s. Проверка аномалий %.2f с", report_date, perf_counter() - started)
        report["anomaly_events"] = store.events
        report["anomaly_status"] = "checked" if outcome.quality_ok else "quality_failed"
    report["quality_warnings"] = [
        f'{c["date"]}: {c["detail"]}' for c in report["quality_checks"]
        if not c["passed"] and c["code"] not in {"similar_charges", "session_order"}
    ]
    report["warnings"] = []
    log_checks(report)
    return {**periods, "business_report": report, "factor_analysis": report["factor_analysis"]}


def _print_report(result):
    # Выводим уже сохранённый результат, в том числе новые предупреждения.
    print(json.dumps(result["business_report"], ensure_ascii=False, indent=2, allow_nan=False))


def run_report(report_date, period, input_path=None):
    run_id = start_run("report", report_date)
    logger.info("Запуск %s (report), дата %s", run_id, report_date)

    try:
        result = process_date(report_date, period, input_path) if input_path else process_date(report_date, period)
        finish_run(run_id, factor_result=result.get("factor_analysis"),
                       business_result=result["business_report"])
        log_saved(run_id, "report", report_date, result)

    except Exception as exc:
        fail_run(run_id, safe_error(exc))
        logger.error("Ошибка запуска %s (report) за %s, тип %s", run_id, report_date, type(exc).__name__)
        raise
    _print_report(result)
    return result


def run_replay(start_date, end_date, input_path=None):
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
        logger.info("Запуск %s (replay), дата %s", run_id, report_date)
        try:
            result = process_date(report_date, "day", input_path) if input_path else process_date(report_date, "day")
            complete_replay(run_id, report_date, factor_result=result.get("factor_analysis"),
                       business_result=result["business_report"])
        except Exception as exc:
            fail_run(run_id, safe_error(exc))
            logger.error("Ошибка запуска %s (replay) за %s, тип %s", run_id, report_date, type(exc).__name__)
            raise

        log_saved(run_id, "replay", report_date, result)
        _print_report(result)
        return report_date


def run_backfill(start_date, end_date, period, input_path=None):
    if start_date > end_date:
        raise ValueError("Дата начала не может быть позже даты окончания")

    current_date = start_date

    while current_date <= end_date:
        run_id = start_run("backfill", current_date)
        logger.info("Запуск %s (backfill), дата %s", run_id, current_date)

        try:
            result = process_date(current_date, period, input_path) if input_path else process_date(current_date, period)
            finish_run(run_id, factor_result=result.get("factor_analysis"),
                       business_result=result["business_report"])
            log_saved(run_id, "backfill", current_date, result)

        except Exception as exc:
            fail_run(run_id, safe_error(exc))
            logger.error("Ошибка запуска %s (backfill) за %s, тип %s", run_id, current_date, type(exc).__name__)
            raise

        _print_report(result)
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

    subparsers.add_parser("doctor", help="Проверить настройки без сети")
    bot_parser = subparsers.add_parser("bot", help="Запустить бота в терминале")
    bot_parser.add_argument("--mode", choices=["preview", "demo", "live"], default="preview")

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

    for command_parser in (report_parser, replay_parser, backfill_parser):
        command_parser.add_argument("--input", type=Path,
                                    help="Локальные дневные агрегаты JSON; без сети")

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
    analytics_parser.add_argument("--confirmed", action="store_true", help="Устаревший ключ; автоматические проверки не отключаются")
    analytics_parser.add_argument("--save", action="store_true",
                                  help="Сохранить офлайн-расчёт в локальной SQLite")

    return parser


def doctor():
    settings = load_settings()
    bot_ready = find_spec("prime.bot_local") is not None
    print("Локальная проверка без запросов к базе и Telegram")
    print("Схема", settings.db_schema, "· UTC")
    print("Учебные даты", settings.replay_start, "—", settings.replay_end)
    print("Порог", settings.alert_multiplier, "· недель", settings.alert_weeks)
    print("База курса", "строка задана" if connection_string(settings) else "нужен PRIME_DSN или PRIME_COURSE_ENV")
    print("Модуль бота", "есть" if bot_ready else "ещё не установлен")
    linked = settings.telegram_token and settings.telegram_chat_id
    print("Привязка в .env проекта", "задана" if linked else "нет")
    print("SQLite", settings.state_db.resolve())
    print("Журнал", settings.log_path.resolve())
    logger.info("Выполнена локальная проверка настроек")


def main():
    try:
        run_command()
    except KeyboardInterrupt:
        print("Работа остановлена.")
    except Exception as exc:
        logger.error("Ошибка команды (%s)", type(exc).__name__)
        raise SystemExit(safe_error(exc)) from None


def run_command():
    parser = build_parser()
    args = parser.parse_args()
    setup_logging()

    if args.command == "doctor":
        doctor()
        return
    if args.command == "bot":
        if find_spec("prime.bot_local") is None:
            parser.error("Сначала добавьте модуль Telegram-бота в src/prime.")
        from .bot_local import start
        os.environ["PRIME_MODE"] = args.mode
        start()
        return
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
            result.pop("_inputs", None)
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"Ошибка входных данных бизнес-отчёта: {safe_error(exc)}")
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
            parser.error(f"Ошибка входных данных факторного анализа: {safe_error(exc)}")
        return

    if args.command == "report":
        run_report(args.date, args.period, args.input)
        return

    if args.command == "replay":
        try:
            run_replay(args.start, args.end, args.input)
        except ReplayBusyError as exc:
            logger.error("%s", exc)
            parser.exit(1, f"{exc}\n")
        return

    if args.command == "backfill":
        run_backfill(
            args.start,
            args.end,
            args.period,
            args.input,
        )


if __name__ == "__main__":
    main()
