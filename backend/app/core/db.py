"""Database engine. Sessions are added in M0 task 5 (tenant-scoped only)."""

from functools import lru_cache

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import get_settings


@lru_cache(maxsize=1)
def _engine() -> AsyncEngine:
    settings = get_settings()
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=10,
        max_overflow=5,
        pool_pre_ping=True,
    )


async def ping_database() -> None:
    """Readiness probe. Touches no table, so it needs no tenant context."""
    async with _engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def dispose_engine() -> None:
    if _engine.cache_info().currsize:
        await _engine().dispose()
