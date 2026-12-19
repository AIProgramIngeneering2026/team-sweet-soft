"""Структурированные события приложения."""

import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

logger = logging.getLogger("sweetsoft.events")


def log_event(level: int, event: str, **fields: object) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        **fields,
    }
    logger.log(level, json.dumps(record, ensure_ascii=True))


@contextmanager
def application_logging():
    """Писать по одному JSON на строку stdout в течение работы сервиса."""
    handler = logging.StreamHandler(sys.stdout)
    previous_level, previous_propagate = logger.level, logger.propagate
    access = logging.getLogger("uvicorn.access")
    previous_access = access.disabled
    dependencies = [logging.getLogger(name) for name in ("httpx", "httpcore", "sc2reader")]
    previous_levels = [dependency.level for dependency in dependencies]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    # URL, HTTP-заголовки и диагностика парсера могут содержать пользовательские данные.
    access.disabled = True
    for dependency in dependencies:
        dependency.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for dependency, level in zip(dependencies, previous_levels):
            dependency.setLevel(level)
        access.disabled = previous_access
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
