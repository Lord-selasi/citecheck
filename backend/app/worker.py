"""Arq worker (SPEC §2.1): ingestion jobs, offline-pack builds, scheduled maintenance."""

from typing import Any, ClassVar

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import SystemJob, system_session
from app.core.logging import configure_logging, get_logger

log = get_logger(__name__)

# Months of query_log partitions kept ready ahead of time.
PARTITION_MONTHS_AHEAD = 3


async def startup(_ctx: dict[str, Any]) -> None:
    configure_logging(get_settings().log_level)
    log.info("worker_started")


async def heartbeat(ctx: dict[Any, Any], *args: Any, **kwargs: Any) -> str:
    """Trivial job used to check the queue end to end."""
    return "ok"


async def ensure_query_log_partitions(ctx: dict[Any, Any], *args: Any, **kwargs: Any) -> int:
    """Create upcoming monthly partitions; alert if the default partition is in use.

    A row in the default partition means a month was missing when it was logged. Nothing
    is lost (that is what the default is for), but the month can no longer be created
    until an operator moves those rows, so this must be loud.
    """
    async with system_session(SystemJob.PARTITION_MAINTENANCE) as session:
        created = (
            await session.execute(
                text("SELECT activity.ensure_query_log_partitions(:n)"),
                {"n": PARTITION_MONTHS_AHEAD},
            )
        ).scalar_one()
        stray = (
            await session.execute(text("SELECT activity.query_log_default_rows()"))
        ).scalar_one()
    log.info("query_log_partitions_checked", created=created)
    if stray:
        log.error("query_log_default_partition_in_use", rows=stray)
    return int(created)


class WorkerSettings:
    functions: ClassVar[list[Any]] = [heartbeat, ensure_query_log_partitions]
    cron_jobs: ClassVar[list[Any]] = [
        cron(ensure_query_log_partitions, hour={2}, minute={15}, run_at_startup=True),
    ]
    on_startup = startup
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url.get_secret_value())
