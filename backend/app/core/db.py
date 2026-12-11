"""Database access (SPEC §5.6, BUILD_PLAN M0 task 5).

The only ways to get a session are `tenant_session(ctx)`, `system_session(job)` and
`platform_admin_session(ctx)`. Both open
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


async def _apply_context(
    session: AsyncSession,
    ctx: TenantContext,
    *,
    platform_admin: bool = False,
    job: SystemJob | None = None,
) -> None:
    # Every setting is written explicitly, so nothing can leak in from elsewhere.
    await session.execute(
        text(
            "SELECT set_config('app.tenant_id', :tenant_id, true), "
            "set_config('app.user_id', :user_id, true), "
            "set_config('app.include_unpublished', :unpub, true), "
            "set_config('app.platform_admin', :platform, true), "
            "set_config('app.system_job', :job, true), "
            "set_config('app.decision_id', '', true)"
        ),
        {
            "tenant_id": str(ctx.tenant_id),
            "user_id": str(ctx.user_id) if ctx.user_id else "",
            "unpub": "on" if ctx.include_unpublished else "off",
            "platform": "true" if platform_admin else "false",
            # A named job with no user reads the whole tenant (all audiences); a user
            # session is limited by that user's clearance and unit (owner rule 3).
            "job": job.value if job is not None and ctx.user_id is None else "",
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

    The tenant id comes from app.tenant_id_for_code(), a narrow SECURITY DEFINER function
    (owner decision 5); no role bypasses RLS. Jobs have no user, so they can never take a
    publish/retire decision.
    """
    if not isinstance(job, SystemJob):
        raise MissingTenantContextError("system_session requires a named SystemJob")
    code = get_settings().tenant_code
    async with _sessionmaker()() as session, session.begin():
        tenant_id = (
            await session.execute(text("SELECT app.tenant_id_for_code(:code)"), {"code": code})
        ).scalar_one()
        if tenant_id is None:
            raise MissingTenantContextError(f"tenant {code!r} not found or not active")
        ctx = TenantContext(
            tenant_id=tenant_id,
            user_id=None,
            include_unpublished=job in _JOBS_SEEING_UNPUBLISHED,
        )
        await _apply_context(session, ctx, job=job)
        yield session


@asynccontextmanager
async def platform_admin_session(ctx: TenantContext) -> AsyncIterator[AsyncSession]:
    """The only code path that may write shared national documents (owner decision 4).

    Sets app.platform_admin = 'true'. The database still requires a
    `platform_admin_write` audit_event in the same transaction, or the commit fails.
    Who may call this is decided by the caller from DB permissions (M1).
    """
    if not isinstance(ctx, TenantContext) or ctx.user_id is None:
        raise MissingTenantContextError("platform admin writes need an acting user")
    async with _sessionmaker()() as session, session.begin():
        await _apply_context(session, ctx, platform_admin=True)
        yield session


async def bind_decision(session: AsyncSession, approval_id: uuid.UUID) -> None:
    """Attach an approval (inserted in this transaction) so chunk status may change.

    The database checks the approval belongs to this transaction and the acting user,
    and that its decision matches each chunk transition (owner decision 3).
    """
    await session.execute(
        text("SELECT set_config('app.decision_id', :id, true)"), {"id": str(approval_id)}
    )


async def ping_database() -> None:
    """Readiness probe. Touches no table, so it needs no tenant context."""
    async with _engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def dispose_engine() -> None:
    if _engine.cache_info().currsize:
        await _engine().dispose()
    _sessionmaker.cache_clear()
    _engine.cache_clear()
