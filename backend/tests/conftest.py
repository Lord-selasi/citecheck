"""Shared test setup.

Unit tests need no services. Database tests use the `citecheck_test` database: the
session fixture drops every app schema and re-runs the migrations from scratch, so the
migration itself is exercised on every run.
"""

import asyncio
import os
import subprocess
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest

# Point the app's own session helpers at the test database before anything imports them.
if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

from app.core.ids import uuid7

APP_SCHEMAS = "activity_part, audit, activity, content, identity, app"


def _asyncpg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


def owner_dsn() -> str:
    return _asyncpg_dsn(os.environ["TEST_MIGRATION_DATABASE_URL"])


def rw_dsn() -> str:
    return _asyncpg_dsn(os.environ["TEST_DATABASE_URL"])


@pytest.fixture(scope="session")
async def migrated_db() -> None:
    if not os.environ.get("TEST_MIGRATION_DATABASE_URL"):
        pytest.skip("database tests need TEST_MIGRATION_DATABASE_URL (run via make test)")
    conn = await asyncpg.connect(owner_dsn())
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {APP_SCHEMAS} CASCADE")
        await conn.execute("DROP TABLE IF EXISTS public.alembic_version")
    finally:
        await conn.close()
    # Subprocess: alembic's env.py runs its own event loop.
    result = await asyncio.to_thread(
        subprocess.run,
        ["alembic", "upgrade", "head"],
        env={**os.environ, "ALEMBIC_DATABASE_URL": os.environ["TEST_MIGRATION_DATABASE_URL"]},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"migration failed:\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}")


@pytest.fixture
async def owner(migrated_db: None) -> AsyncIterator[asyncpg.Connection]:
    """app_owner connection: used only to arrange data and to play the attacker who
    edits rows directly. RLS is FORCED, so even the owner needs a tenant context."""
    conn = await asyncpg.connect(owner_dsn())
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
async def rw(migrated_db: None) -> AsyncIterator[asyncpg.Connection]:
    """app_rw connection: what api and worker use."""
    conn = await asyncpg.connect(rw_dsn())
    try:
        yield conn
    finally:
        await conn.close()


async def set_tenant(conn: asyncpg.Connection, tenant_id: uuid.UUID | str | None) -> None:
    """Transaction-local tenant context; call inside `async with conn.transaction()`."""
    await conn.execute(
        "SELECT set_config('app.tenant_id', $1, true)", "" if tenant_id is None else str(tenant_id)
    )


async def new_tenant(owner: asyncpg.Connection) -> uuid.UUID:
    tenant_id = uuid7()
    code = "T" + tenant_id.hex[-12:].upper()
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        await owner.execute(
            "INSERT INTO content.tenant (id, code, name) VALUES ($1, $2, 'Test tenant')",
            tenant_id,
            code,
        )
    return tenant_id


async def active_user(owner: asyncpg.Connection, tenant_id: uuid.UUID) -> uuid.UUID:
    """An active user with no unit and public clearance (owner rule 3: reads need one)."""
    user_id = uuid7()
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        await owner.execute(
            """INSERT INTO identity.app_user (id, tenant_id, service_number, display_name,
                 status) VALUES ($1, $2, $3, 'Test user', 'active')""",
            user_id,
            tenant_id,
            "U" + user_id.hex[-12:],
        )
    return user_id
