import logging

from .config import load_settings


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
            logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.set_name("prime_file")
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    return logger
