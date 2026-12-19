import logging
import sys

from pythonjsonlogger.json import JsonFormatter

from app.core.config import settings
from app.core.request_log import request_id_var

_LOGGING_CONFIGURED = False


class ServiceNameFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "service"):
            record.service = record.name
        return True


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        request_id = request_id_var.get()
        if request_id is not None:
            record.request_id = request_id
        return True


def configure_logging(service_name: str) -> logging.Logger:
    global _LOGGING_CONFIGURED

    log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    formatter = JsonFormatter(
        fmt="{asctime}{levelname}{name}{message}",
        style="{",
        rename_fields={
            "asctime": "timestamp",
            "levelname": "level",
            "name": "logger",
        },
    )
    handler.addFilter(ServiceNameFilter())
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    if not _LOGGING_CONFIGURED:
        root_logger.handlers.clear()
        root_logger.addHandler(handler)
        _LOGGING_CONFIGURED = True

    for logger_name in ("uvicorn", "uvicorn.error", "aio_pika"):
        logger = logging.getLogger(logger_name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(log_level)

    # uvicorn writes an access line only if this logger has a handler. app.core.request_log writes the line
    # instead, because uvicorn's includes the query string.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False

    return logging.getLogger(service_name)
