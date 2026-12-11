"""Session helper (BUILD_PLAN M0 task 5): no session without tenant context."""

import re
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text

from app.core import db
from app.core.db import (
    MissingTenantContextError,
    SystemJob,
    TenantContext,
    system_session,
    tenant_session,
)
from app.worker import ensure_query_log_partitions
from tests.conftest import new_tenant
from tests.world import World, build_world

pytestmark = pytest.mark.integration

APP_DIR = Path(__file__).resolve().parents[2] / "app"


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


async def test_tenant_session_sets_context(world: World) -> None:
    ctx = TenantContext(tenant_id=world.tenant_id, user_id=world.user_id)
    async with tenant_session(ctx) as session:
        row = (
            await session.execute(
                text(
                    "SELECT app.current_tenant(), current_setting('app.user_id', true), "
                    "app.include_unpublished()"
                )
            )
        ).one()
        queries = (await session.execute(text("SELECT id FROM activity.query_log"))).all()
    assert row[0] == world.tenant_id
    assert row[1] == str(world.user_id)
    assert row[2] is False
    assert [q[0] for q in queries] == [world.query_id]


async def test_pooled_connection_forgets_context(world: World) -> None:
    async with tenant_session(TenantContext(tenant_id=world.tenant_id, user_id=None)) as s:
        await s.execute(text("SELECT 1"))
    # Reach under the helper on purpose: this is what any later checkout would see.
    async with db._engine().connect() as conn:
        tenant = (await conn.execute(text("SELECT app.current_tenant()"))).scalar_one()
        rows = (await conn.execute(text("SELECT count(*) FROM activity.query_log"))).scalar_one()
    assert tenant is None
    assert rows == 0


@pytest.mark.parametrize("bad", [None, "tenant", {"tenant_id": "x"}, 42])
async def test_tenant_session_refuses_anything_but_a_context(bad: Any) -> None:
    with pytest.raises(MissingTenantContextError):
        async with tenant_session(bad):
            pass


def test_context_requires_uuid_tenant() -> None:
    with pytest.raises(MissingTenantContextError):
        TenantContext(tenant_id="01a2-not-a-uuid", user_id=None)  # type: ignore[arg-type]
    with pytest.raises(MissingTenantContextError):
        TenantContext(tenant_id=uuid.uuid4(), user_id="someone")  # type: ignore[arg-type]


async def test_error_rolls_back(world: World) -> None:
    marker = uuid.uuid4()
    ctx = TenantContext(tenant_id=world.tenant_id, user_id=world.user_id)
    with pytest.raises(RuntimeError, match="boom"):
        async with tenant_session(ctx) as session:
            await session.execute(
                text(
                    "INSERT INTO activity.offline_event (id, tenant_id, user_id, occurred_at, kind)"
                    " VALUES (:id, :t, :u, now(), 'search')"
                ),
                {"id": marker, "t": world.tenant_id, "u": world.user_id},
            )
            raise RuntimeError("boom")
    async with tenant_session(ctx) as session:
        found = (
            await session.execute(
                text("SELECT count(*) FROM activity.offline_event WHERE id = :id"), {"id": marker}
            )
        ).scalar_one()
    assert found == 0


async def test_system_session_resolves_configured_tenant(owner: asyncpg.Connection) -> None:
    gps_id = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    async with system_session(SystemJob.PARTITION_MAINTENANCE) as session:
        row = (
            await session.execute(
                text(
                    "SELECT app.current_tenant(), app.include_unpublished(), "
                    "app.platform_admin(), current_setting('app.user_id', true)"
                )
            )
        ).one()
    assert row[0] == gps_id
    assert row[1] is False
    assert row[2] is False
    assert row[3] == ""  # jobs have no user, so they can never take a decision


async def test_ingestion_job_sees_unpublished() -> None:
    async with system_session(SystemJob.INGESTION) as session:
        flag = (await session.execute(text("SELECT app.include_unpublished()"))).scalar_one()
    assert flag is True


async def test_system_session_requires_named_job() -> None:
    with pytest.raises(MissingTenantContextError):
        async with system_session("partition_maintenance"):  # type: ignore[arg-type]
            pass


async def test_partition_maintenance_job_runs() -> None:
    created = await ensure_query_log_partitions({})
    assert created == 0  # the migration already made 12 months


def test_only_db_module_sets_privileged_settings() -> None:
    """Privileged settings are set only by app/core/db.py helpers."""
    forbidden = re.compile(
        r"app\.platform_admin|app\.decision_id|app\.include_unpublished|app\.system_job"
    )
    offenders = [
        str(path.relative_to(APP_DIR))
        for path in APP_DIR.rglob("*.py")
        if path.name != "db.py" and forbidden.search(path.read_text())
    ]
    assert offenders == []


def test_only_db_module_creates_engines_or_sessions() -> None:
    """Nothing outside app/core/db.py may open its own database access."""
    forbidden = re.compile(
        r"create_async_engine|create_engine|async_sessionmaker|sessionmaker\(|"
        r"AsyncSession\(|asyncpg\.connect|asyncpg\.create_pool"
    )
    offenders = [
        str(path.relative_to(APP_DIR))
        for path in APP_DIR.rglob("*.py")
        if path.name != "db.py" and forbidden.search(path.read_text())
    ]
    assert offenders == []
