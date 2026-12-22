import logging
from logging.handlers import RotatingFileHandler

MAX_LOG_SIZE = 5 * 1024 * 1024  # bytes
LOG_BACKUPS = 3

logger = logging.getLogger("lrcdl")
logger.setLevel(logging.INFO)
# Without a handler, Python would print warnings to stderr when no log file is used
logger.addHandler(logging.NullHandler())

def add_log_file(path):
    handler = RotatingFileHandler(
        path,
        maxBytes=MAX_LOG_SIZE,
        backupCount=LOG_BACKUPS,
        encoding="utf-8",
        errors="backslashreplace"  # File names aren't always valid UTF-8
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    return handler

def remove_log_file(handler):
    logger.removeHandler(handler)
    handler.close()
