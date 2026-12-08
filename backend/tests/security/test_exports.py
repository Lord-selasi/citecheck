"""M1.0b (owner, 2026-12-08): export requester and approver must differ, in the DB."""

import uuid

import asyncpg
import pytest

from app.core.ids import uuid7
from tests.conftest import new_tenant, set_tenant
from tests.world import AuditSeq, World, audit_row, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


async def act_as(conn: asyncpg.Connection, world: World, user: uuid.UUID) -> None:
    await set_tenant(conn, world.tenant_id)
    await conn.execute("SELECT set_config('app.user_id', $1, true)", str(user))


async def audit(conn: asyncpg.Connection, world: World, action: str, export_id: uuid.UUID) -> None:
    seq = AuditSeq()
    seq.value = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", world.tenant_id
    )
    await audit_row(conn, world.tenant_id, seq, action, "export", str(export_id))


async def request(
    conn: asyncpg.Connection, world: World, user: uuid.UUID, *, audited: bool = True
) -> uuid.UUID:
    export_id = uuid7()
    await act_as(conn, world, user)
    await conn.execute(
        """INSERT INTO activity.export_request (id, tenant_id, requested_by, scope, reason)
           VALUES ($1, $2, $3, '{"months": ["2026-11"]}', 'Monthly accountability export')""",
        export_id,
        world.tenant_id,
        user,
    )
    if audited:
        await audit(conn, world, "export_requested", export_id)
    return export_id


async def decide(
    conn: asyncpg.Connection,
    world: World,
    export_id: uuid.UUID,
    user: uuid.UUID,
    decision: str = "approve",
    *,
    audited: bool = True,
) -> None:
    await act_as(conn, world, user)
    await conn.execute(
        """INSERT INTO activity.export_approval (id, export_id, approved_by, decision)
           VALUES ($1, $2, $3, $4)""",
        uuid7(),
        export_id,
        user,
        decision,
    )
    if audited:
        action = "export_approved" if decision == "approve" else "export_rejected"
        await audit(conn, world, action, export_id)


async def give_admin_export_request(owner: asyncpg.Connection, world: World) -> None:
    """Admin holds both export.request and export.approve, the case the rule exists for."""
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        await owner.execute(
            "UPDATE identity.role SET permissions = permissions || '{export.request}' "
            "WHERE name = 'tenant_admin'"
        )


async def test_different_users_request_and_approve(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        export_id = await request(rw, world, world.user_id)
    async with rw.transaction():
        await decide(rw, world, export_id, world.admin_id)


async def test_requester_cannot_approve_own_export(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    await give_admin_export_request(owner, world)
    async with rw.transaction():
        export_id = await request(rw, world, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot approve"):
        async with rw.transaction():
            await decide(rw, world, export_id, world.admin_id)


async def test_requester_cannot_reject_own_export_either(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    await give_admin_export_request(owner, world)
    async with rw.transaction():
        export_id = await request(rw, world, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot approve"):
        async with rw.transaction():
            await decide(rw, world, export_id, world.admin_id, "reject")


async def test_forged_approver_rejected(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        export_id = await request(rw, world, world.user_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="acting user"):
        async with rw.transaction():
            await act_as(rw, world, world.user_id)
            await rw.execute(
                """INSERT INTO activity.export_approval (id, export_id, approved_by, decision)
                   VALUES ($1, $2, $3, 'approve')""",
                uuid7(),
                export_id,
                world.admin_id,  # claims the admin approved it
            )


async def test_approver_needs_permission(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    # The admin requests; the officer (export.request only, no export.approve) tries to
    # approve someone else's export.
    await give_admin_export_request(owner, world)
    async with rw.transaction():
        export_id = await request(rw, world, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not approve"):
        async with rw.transaction():
            await decide(rw, world, export_id, world.user_id)


async def test_requester_needs_permission(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not request"):
        async with rw.transaction():
            await request(rw, world, world.admin_id)


async def test_one_decision_per_export(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        export_id = await request(rw, world, world.user_id)
    async with rw.transaction():
        await decide(rw, world, export_id, world.admin_id)
    with pytest.raises(asyncpg.UniqueViolationError):
        async with rw.transaction():
            await decide(rw, world, export_id, world.admin_id, "reject")


@pytest.mark.parametrize("stage", ["request", "decision"])
async def test_unaudited_export_steps_fail_at_commit(
    rw: asyncpg.Connection, world: World, stage: str
) -> None:
    if stage == "request":
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="export_requested"):
            async with rw.transaction():
                await request(rw, world, world.user_id, audited=False)
        return
    async with rw.transaction():
        export_id = await request(rw, world, world.user_id)
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="export_approved"):
        async with rw.transaction():
            await decide(rw, world, export_id, world.admin_id, audited=False)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE activity.export_approval SET approved_by = requested_by "
        "FROM activity.export_request r WHERE r.id = export_id",
        "UPDATE activity.export_request SET requested_by = requested_by",
        "DELETE FROM activity.export_approval",
    ],
)
async def test_export_records_are_append_only(
    rw: asyncpg.Connection, world: World, statement: str
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await act_as(rw, world, world.admin_id)
            await rw.execute(statement)
