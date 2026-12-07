"""structlog JSON logging (SPEC §10).

Application logs carry request IDs, user ID, latency and outcome, and **never question
text, transcripts, answers or tokens**. The scrubber below is a safety net: code should
never pass those fields, but if it does they are replaced before rendering.
"""

import logging
import sys
from collections.abc import MutableMapping
from typing import Any

import orjson
import structlog

# Keys whose values must never reach a log line (SPEC §10).
FORBIDDEN_LOG_KEYS = frozenset(
    {
        "question",
        "question_text",
        "question_masked",
        "question_original",
        "transcript",
        "answer",
        "answer_json",
        "quote",
        "text",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "password",
        "otp",
        "secret",
        "phone",
    }
)
REDACTED = "[redacted]"


def scrub_forbidden_keys(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key in list(event_dict):
        if key.lower() in FORBIDDEN_LOG_KEYS:
            event_dict[key] = REDACTED
    return event_dict


def _orjson_dumps(obj: Any, default: Any = None) -> str:
    return orjson.dumps(obj, default=default).decode()


def configure_logging(level: str = "INFO") -> None:
    shared: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        scrub_forbidden_keys,
        structlog.processors.format_exc_info,
    ]
    structlog.configure(
        processors=[*shared, structlog.processors.JSONRenderer(serializer=_orjson_dumps)],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )
    # Library loggers (uvicorn errors, alembic) go through stdlib at the same level.
    logging.basicConfig(level=level, stream=sys.stdout, format="%(message)s")
    logging.getLogger("uvicorn.access").disabled = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
