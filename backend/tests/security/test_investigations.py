"""M1.0c (owner, 2026-12-08): original-question reads need a case reference and a
written reason, are audited, and appear in a monthly report for tenant_admin."""

from datetime import UTC, datetime

import asyncpg
import pytest
from sqlalchemy import text

from app.audit.investigations import (
    InvestigationRequestError,
    monthly_investigation_report,
    read_original_question,
)
from app.core.db import TenantContext, tenant_session
from app.core.ids import uuid7
from tests.conftest import new_tenant, set_tenant
from tests.world import FAKE_CIPHERTEXT, World, build_world

pytestmark = pytest.mark.integration

REASON = "Complaint 77 alleges misuse; checking the officer's exact wording."


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


def as_user(world: World, user: object) -> TenantContext:
    return TenantContext(tenant_id=world.tenant_id, user_id=user)  # type: ignore[arg-type]


async def test_auditor_reads_original_with_case_and_reason(world: World) -> None:
    async with tenant_session(as_user(world, world.admin_id)) as session:
        ciphertext = await read_original_question(
            session,
            query_id=world.query_id,
            query_created_at=world.query_created_at,
            case_reference="CASE-2026-0042",
            reason=REASON,
        )
    assert ciphertext == FAKE_CIPHERTEXT


@pytest.mark.parametrize(
    ("case_reference", "reason"),
    [("", REASON), ("  ", REASON), ("CASE-1", ""), ("CASE-1", "too short")],
)
async def test_case_reference_and_reason_required(
    world: World, case_reference: str, reason: str
) -> None:
    with pytest.raises(InvestigationRequestError):
        async with tenant_session(as_user(world, world.admin_id)) as session:
            await read_original_question(
                session,
                query_id=world.query_id,
                query_created_at=world.query_created_at,
                case_reference=case_reference,
                reason=reason,
            )


async def test_database_rejects_token_reason_even_without_the_app(
    rw: asyncpg.Connection, world: World
) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute("SELECT set_config('app.user_id', $1, true)", str(world.admin_id))
            await rw.fetchval(
                "SELECT activity.read_question_original($1, $2, $3, 'CASE-1', 'x')",
                uuid7(),
                world.query_id,
                world.query_created_at,
            )


async def test_read_without_audit_fails_at_commit(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="log_read_investigation"):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute("SELECT set_config('app.user_id', $1, true)", str(world.admin_id))
            await rw.fetchval(
                "SELECT activity.read_question_original($1, $2, $3, 'CASE-1', $4)",
                uuid7(),
                world.query_id,
                world.query_created_at,
                REASON,
            )


async def test_user_without_permission_cannot_read(world: World) -> None:
    with pytest.raises(Exception, match="may not read original questions"):
        async with tenant_session(as_user(world, world.user_id)) as session:
            await read_original_question(
                session,
                query_id=world.query_id,
                query_created_at=world.query_created_at,
                case_reference="CASE-1",
                reason=REASON,
            )


async def test_app_role_cannot_select_original_column(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        await set_tenant(rw, world.tenant_id)
        # Every other column, and counting, still work.
        assert await rw.fetchval("SELECT count(*) FROM activity.query_log") == 1
        assert await rw.fetchval("SELECT question_masked FROM activity.query_log") is not None
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.fetchval("SELECT question_original_enc FROM activity.query_log")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.fetch("SELECT * FROM activity.query_log")


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM activity.investigation_read",
        "INSERT INTO activity.investigation_read (id) VALUES (gen_random_uuid())",
    ],
)
async def test_app_role_cannot_touch_investigation_table(
    rw: asyncpg.Connection, world: World, statement: str
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute(statement)


async def test_monthly_report_for_tenant_admin(world: World) -> None:
    async with tenant_session(as_user(world, world.admin_id)) as session:
        await read_original_question(
            session,
            query_id=world.query_id,
            query_created_at=world.query_created_at,
            case_reference="CASE-2026-0042",
            reason=REASON,
        )
    this_month = datetime.now(UTC).date().replace(day=1)
    async with tenant_session(as_user(world, world.admin_id)) as session:
        rows = await monthly_investigation_report(session, this_month)
        older = await monthly_investigation_report(session, this_month.replace(year=2000))
    assert [r.case_reference for r in rows] == ["CASE-0001", "CASE-2026-0042"]
    assert rows[1].reason == REASON
    assert rows[1].auditor_name == "Test Admin"
    assert older == []


async def test_monthly_report_refused_to_others(world: World) -> None:
    with pytest.raises(Exception, match="only a tenant_admin"):
        async with tenant_session(as_user(world, world.user_id)) as session:
            await session.execute(
                text("SELECT * FROM activity.investigation_report(:m)"),
                {"m": datetime.now(UTC).date()},
            )
