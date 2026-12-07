"""Database access (SPEC §5.6, BUILD_PLAN M0 task 5).

The only way to get a session is `tenant_session(ctx)` or `system_session(job)`. Both open
a transaction and set `app.tenant_id` / `app.user_id` with `set_config(..., true)`
(transaction-local), so a pooled connection never carries one request's tenant into the
next. Nothing else in the app may create engines or sessions (a test enforces this).
"""

import enum
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings


class MissingTenantContextError(RuntimeError):
    """Raised when code tries to reach the database without a tenant context."""


@dataclass(frozen=True, slots=True)
class TenantContext:
    """Who the transaction acts for. Built only from the verified token plus the database
    (CLAUDE.md rule 5), or by `system_session` for a named job. Never from model output.
    """

    tenant_id: uuid.UUID
    user_id: uuid.UUID | None
    # Curators' review screens and ingestion need draft chunks; officers never do.
    # Must be derived from DB permissions by the caller.
    include_unpublished: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, uuid.UUID):
            raise MissingTenantContextError("tenant_id must be a UUID")
        if self.user_id is not None and not isinstance(self.user_id, uuid.UUID):
            raise MissingTenantContextError("user_id must be a UUID or None")


class SystemJob(enum.StrEnum):
    """Named system jobs allowed to open a session without a user (M0 task 5)."""

    PARTITION_MAINTENANCE = "partition_maintenance"
    INGESTION = "ingestion"
    AUDIT_CHECKPOINT = "audit_checkpoint"
    AUDIT_VERIFY = "audit_verify"
    OFFLINE_PACK_BUILD = "offline_pack_build"
    HR_ROSTER_CHECK = "hr_roster_check"
    EVAL = "eval"


# Jobs that legitimately work on unpublished content.
_JOBS_SEEING_UNPUBLISHED = frozenset({SystemJob.INGESTION, SystemJob.EVAL})


@lru_cache(maxsize=1)
def _engine() -> AsyncEngine:
    settings = get_settings()
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=10,
        max_overflow=5,
        pool_pre_ping=True,
    )


@lru_cache(maxsize=1)
def _sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(_engine(), expire_on_commit=False, autoflush=False)


async def _apply_context(session: AsyncSession, ctx: TenantContext) -> None:
    await session.execute(
        text(
            "SELECT set_config('app.tenant_id', :tenant_id, true), "
            "set_config('app.user_id', :user_id, true), "
            "set_config('app.include_unpublished', :unpub, true)"
        ),
        {
            "tenant_id": str(ctx.tenant_id),
            "user_id": str(ctx.user_id) if ctx.user_id else "",
            "unpub": "on" if ctx.include_unpublished else "off",
        },
    )


@asynccontextmanager
async def tenant_session(ctx: TenantContext) -> AsyncIterator[AsyncSession]:
    """One transaction scoped to `ctx`. Commits on success, rolls back on error."""
    if not isinstance(ctx, TenantContext):
        raise MissingTenantContextError("tenant_session requires a TenantContext")
    async with _sessionmaker()() as session, session.begin():
        await _apply_context(session, ctx)
        yield session


@asynccontextmanager
async def system_session(job: SystemJob) -> AsyncIterator[AsyncSession]:
    """Session for a named system job, scoped to the configured tenant (TENANT_CODE).

    The tenant id is resolved through the content.tenant RLS policy, which lets a
    transaction that sets app.tenant_code see only that tenant's row.
    """
    if not isinstance(job, SystemJob):
        raise MissingTenantContextError("system_session requires a named SystemJob")
    code = get_settings().tenant_code
    async with _sessionmaker()() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.tenant_code', :code, true)"), {"code": code}
        )
        tenant_id = (
            await session.execute(
                text("SELECT id FROM content.tenant WHERE code = :code"), {"code": code}
            )
        ).scalar_one_or_none()
        if tenant_id is None:
            raise MissingTenantContextError(f"tenant {code!r} not found")
        await session.execute(text("SELECT set_config('app.tenant_code', '', true)"))
        ctx = TenantContext(
            tenant_id=tenant_id,
            user_id=None,
            include_unpublished=job in _JOBS_SEEING_UNPUBLISHED,
        )
        await _apply_context(session, ctx)
        yield session


async def ping_database() -> None:
    """Readiness probe. Touches no table, so it needs no tenant context."""
    async with _engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def dispose_engine() -> None:
    if _engine.cache_info().currsize:
        await _engine().dispose()
    _sessionmaker.cache_clear()
    _engine.cache_clear()
