import logging
import re

from .config import load_settings


def safe_error(error):
    """Сохраняем короткую причину без адресов и параметров подключения."""
    text = str(error).strip()
    if not text:
        return type(error).__name__
    if re.search(r"://|@|password|token|\bdsn\b|PRIME_DSN|[0-9]+:[a-z0-9_-]{20,}|\[SQL:", text, re.I):
        return f"{type(error).__name__}. Проверьте подключение и настройки доступа."
    return text.splitlines()[0][:240]


def filter_secrets(record):
    text = record.getMessage()
    if re.search(r"://|[0-9]+:[a-z0-9_-]{20,}|(?:password|token|dsn)\s*[=:]", text, re.I):
        record.msg = "Сообщение скрыто, так как содержит параметры доступа или URL."
        record.args = ()
    record.exc_info = None
    record.exc_text = None
    return True


def setup_logging():
    settings = load_settings()
    path = settings.log_path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("prime_monitor")
    logger.setLevel(settings.log_level)
    logger.propagate = False

    for handler in list(logger.handlers):
        if handler.get_name() == "prime_file":
            if handler.baseFilename == str(path):
                return logger
            logging.getLogger("prime.inflation").removeHandler(handler)
            logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.set_name("prime_file")
    handler.addFilter(filter_secrets)
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logging.getLogger("prime.inflation").addHandler(handler)

    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    return logger


def log_checks(report):
    """Сколько проверок прошло, какие проверки требуют внимания."""
    logger = logging.getLogger("prime_monitor")
    checks = report.get("quality_checks", [])
    names = sorted({c["code"] for c in checks})
    issues = [c["date"] + "/" + c["code"] for c in checks if not c["passed"]]
    logger.info(
        "Отчёт %s. Проверки %d из %d прошли. Виды проверок %s. Замечания по датам %s",
        report.get("report_date"), len(checks) - len(issues), len(checks),
        ", ".join(names) or "нет", ", ".join(issues) or "нет",
    )
    status = report.get("anomaly_status")
    if status == "checked":
        anomalies = "найдено " + str(len(report.get("anomaly_events", [])))
    elif status == "quality_failed":
        anomalies = "проверка пропущена из-за качества данных"
    elif status == "offline_unavailable":
        anomalies = "в режиме локального примера не проверяются"
    else:
        anomalies = "нет результата проверки"
    logger.info(
        "Отчёт %s. Аномалии — %s. Инфляция — %s",
        report.get("report_date"), anomalies, report.get("inflation", {}).get("status", "нет данных"),
    )


def log_saved(run_id, mode, day, result):
    report = result["business_report"]
    logging.getLogger("prime_monitor").info(
        "Run %s completed (%s). Дата %s. Результат сохранён. Добавлено предупреждений в очередь %d. "
        "Отправок на этапе расчёта нет.",
        run_id, mode, day, len(report.get("warnings", [])),
    )
