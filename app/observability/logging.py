"""Structured JSON logs. Every line carries the ids bound for the current unit of work
(task, batch_id, document_id), so one search returns a document's whole story across the API,
the reader pool and the agent pool:

    docker compose logs api worker-reader worker-agent | grep <batch_id>
"""

from __future__ import annotations

import logging
import sys

import structlog
from structlog.contextvars import bind_contextvars, clear_contextvars, merge_contextvars

from app.config import settings

_configured = False


def configure_logging() -> None:
    global _configured
    if _configured:
        return
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=settings.log_level)
    structlog.configure(
        processors=[
            merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(settings.log_level)),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    for noisy in ("httpx", "httpcore", "urllib3", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


def get_logger(name: str = "docket-ai"):
    configure_logging()
    return structlog.get_logger(name)


def bind(**ids) -> None:
    bind_contextvars(**{k: v for k, v in ids.items() if v is not None})


def clear() -> None:
    clear_contextvars()
