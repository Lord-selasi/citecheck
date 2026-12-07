"""Arq worker (SPEC §2.1): ingestion jobs, offline-pack builds, scheduled maintenance."""

from typing import Any, ClassVar

from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger

log = get_logger(__name__)


async def startup(_ctx: dict[str, Any]) -> None:
    configure_logging(get_settings().log_level)
    log.info("worker_started")


async def heartbeat(_ctx: dict[str, Any]) -> str:
    """Trivial job used to check the queue end to end."""
    return "ok"


class WorkerSettings:
    functions: ClassVar[list[Any]] = [heartbeat]
    cron_jobs: ClassVar[list[Any]] = []
    on_startup = startup
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url.get_secret_value())
