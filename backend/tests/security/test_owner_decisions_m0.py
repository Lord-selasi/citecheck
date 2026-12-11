"""Owner decisions of 2026-12-07 on M0 items 3, 4 and 5 (docs/DECISIONS.md)."""

import uuid

import asyncpg
import pytest
from sqlalchemy import text

from app.core.db import (
    MissingTenantContextError,
    TenantContext,
    platform_admin_session,
    tenant_session,
)
from app.core.ids import uuid7
from tests.conftest import active_user, new_tenant, set_tenant
from tests.world import AuditSeq, World, audit_row, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


async def context(
    conn: asyncpg.Connection,
    tenant: uuid.UUID,
    *,
    user: uuid.UUID | None = None,
    unpublished: bool = False,
    platform: bool = False,
) -> None:
    await set_tenant(conn, tenant)
    await conn.execute(
        "SELECT set_config('app.user_id', $1, true), "
        "set_config('app.include_unpublished', $2, true), "
        "set_config('app.platform_admin', $3, true)",
        str(user) if user else "",
        "on" if unpublished else "off",
        "true" if platform else "false",
    )


async def visible_chunks(conn: asyncpg.Connection, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    rows = await conn.fetch("SELECT id FROM content.chunk WHERE id = ANY($1::uuid[])", ids)
    return {r["id"] for r in rows}


async def next_seq(conn: asyncpg.Connection, tenant: uuid.UUID) -> AuditSeq:
    seq = AuditSeq()
    seq.value = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", tenant
    )
    return seq


# --- decision 3: drafts within own tenant; status changes only by audited decision ------


async def test_draft_visibility(rw: asyncpg.Connection, world: World) -> None:
    ids = [world.chunk_id, world.draft_chunk_id, world.shared_chunk_id, world.shared_draft_chunk_id]
    async with rw.transaction():  # officer
        await context(rw, world.tenant_id, user=world.user_id)
        assert await visible_chunks(rw, ids) == {world.chunk_id, world.shared_chunk_id}
    async with rw.transaction():  # curator: own-tenant drafts, never shared drafts
        await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
        assert await visible_chunks(rw, ids) == {
            world.chunk_id,
            world.draft_chunk_id,
            world.shared_chunk_id,
        }
    async with rw.transaction():  # platform admin: shared drafts
        await context(rw, world.tenant_id, user=world.user_id, platform=True)
        assert world.shared_draft_chunk_id in await visible_chunks(rw, ids)


async def test_curator_cannot_see_other_tenants_drafts(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    other = await build_world(owner, await new_tenant(owner))
    async with rw.transaction():
        await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
        assert await visible_chunks(rw, [other.draft_chunk_id, other.chunk_id]) == set()


async def test_chunks_are_born_draft(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="created as draft"):
        async with rw.transaction():
            await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
            await rw.execute(
                """INSERT INTO content.chunk (id, version_id, status, text, heading_path,
                     token_count, page_start, page_end, char_start, char_end)
                   VALUES ($1, $2, 'published', 'x', 'h', 1, 1, 1, 0, 1)""",
                uuid7(),
                world.version_id,
            )


@pytest.mark.parametrize("unpublished", [False, True])
async def test_retire_without_decision_rejected(
    rw: asyncpg.Connection, world: World, unpublished: bool
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await context(rw, world.tenant_id, user=world.user_id, unpublished=unpublished)
            await rw.execute(
                "UPDATE content.chunk SET status = 'retired' WHERE id = $1", world.chunk_id
            )


async def retire(
    conn: asyncpg.Connection,
    world: World,
    *,
    user: uuid.UUID | None,
    audit: bool = True,
    decision: str = "retire",
) -> None:
    await context(conn, world.tenant_id, user=user, unpublished=True)
    approval_id = uuid7()
    await conn.execute(
        """INSERT INTO content.approval (id, version_id, stage, decided_by, decision)
           VALUES ($1, $2, 'retire', $3, $4)""",
        approval_id,
        world.version_id,
        world.user_id,
        decision,
    )
    if audit:
        await audit_row(
            conn,
            world.tenant_id,
            await next_seq(conn, world.tenant_id),
            decision,
            "approval",
            str(approval_id),
        )
    await conn.execute("SELECT set_config('app.decision_id', $1, true)", str(approval_id))
    await conn.execute("UPDATE content.chunk SET status = 'retired' WHERE id = $1", world.chunk_id)


async def chunk_status(owner: asyncpg.Connection, world: World) -> str:
    async with owner.transaction():
        await context(owner, world.tenant_id, unpublished=True)
        value = await owner.fetchval(
            "SELECT status::text FROM content.chunk WHERE id = $1", world.chunk_id
        )
    assert isinstance(value, str)
    return value


async def test_retire_through_audited_decision_succeeds(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    async with rw.transaction():
        await retire(rw, world, user=world.user_id)
    assert await chunk_status(owner, world) == "retired"


async def test_decision_without_audit_fails_at_commit(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="no audit_event"):
        async with rw.transaction():
            await retire(rw, world, user=world.user_id, audit=False)
    assert await chunk_status(owner, world) == "published"


async def test_job_without_user_cannot_retire(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="acting user"):
        async with rw.transaction():
            await retire(rw, world, user=None)


async def test_wrong_decision_for_transition_rejected(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="not allowed"):
        async with rw.transaction():
            await retire(rw, world, user=world.user_id, decision="publish")


async def test_decision_from_an_earlier_transaction_cannot_be_reused(
    rw: asyncpg.Connection, world: World
) -> None:
    approval_id = uuid7()
    async with rw.transaction():
        await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
        await rw.execute(
            """INSERT INTO content.approval (id, version_id, stage, decided_by, decision)
               VALUES ($1, $2, 'review', $3, 'approve')""",
            approval_id,
            world.version_id,
            world.user_id,
        )
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="this transaction"):
        async with rw.transaction():
            await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
            await rw.execute("SELECT set_config('app.decision_id', $1, true)", str(approval_id))
            await rw.execute(
                "UPDATE content.chunk SET status = 'retired' WHERE id = $1", world.chunk_id
            )


async def test_approvals_are_immutable(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot be changed"):
        async with rw.transaction():
            await context(rw, world.tenant_id, user=world.user_id, unpublished=True)
            await rw.execute("UPDATE content.approval SET note = 'edited'")


# --- decision 4: shared rows read-only except for the platform admin, always audited -----


async def test_gps_curator_cannot_modify_shared_row(
    owner: asyncpg.Connection, world: World
) -> None:
    gps = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    # Owner rule 3: only an active user of the tenant reads anything, so act as one.
    gps_user = await active_user(owner, gps)
    curator = TenantContext(tenant_id=gps, user_id=gps_user, include_unpublished=True)
    async with tenant_session(curator) as session:
        title = (
            await session.execute(
                text("SELECT title FROM content.document WHERE id = :id"),
                {"id": world.shared_document_id},
            )
        ).scalar_one()
        result = await session.execute(
            text("UPDATE content.document SET title = 'edited' WHERE id = :id"),
            {"id": world.shared_document_id},
        )
        assert result.rowcount == 0  # type: ignore[attr-defined]  # RLS hides it from UPDATE
    assert title != "edited"
    with pytest.raises(Exception, match="row-level security"):
        async with tenant_session(curator) as session:
            await session.execute(
                text(
                    "INSERT INTO content.document (id, tenant_id, title, short_title, doc_type, "
                    "issuing_body, edition_label, edition_date) VALUES (:id, NULL, 'x', :st, "
                    "'act', 'x', '1', '2020-01-01')"
                ),
                {"id": uuid7(), "st": f"forged-{uuid7().hex[-6:]}"},
            )


async def test_platform_admin_write_needs_audit(world: World) -> None:
    ctx = TenantContext(tenant_id=world.tenant_id, user_id=world.user_id)
    with pytest.raises(Exception, match="platform_admin_write"):
        async with platform_admin_session(ctx) as session:
            await session.execute(
                text("UPDATE content.document SET title = 'edited' WHERE id = :id"),
                {"id": world.shared_document_id},
            )


async def test_platform_admin_write_with_audit_succeeds(
    owner: asyncpg.Connection, world: World
) -> None:
    from app.audit.chain import AuditAction, append_audit_event

    # The test world wrote placeholder audit rows; act from a tenant with a clean chain.
    clean_tenant = await new_tenant(owner)
    admin = await active_user(owner, clean_tenant)
    ctx = TenantContext(tenant_id=clean_tenant, user_id=admin)
    async with platform_admin_session(ctx) as session:
        result = await session.execute(
            text("UPDATE content.document SET title = 'Shared Act (2nd)' WHERE id = :id"),
            {"id": world.shared_document_id},
        )
        assert result.rowcount == 1  # type: ignore[attr-defined]
        await append_audit_event(
            session,
            action=AuditAction.PLATFORM_ADMIN_WRITE,
            actor_id=admin,
            target_type="document",
            target_id=str(world.shared_document_id),
        )


async def test_platform_admin_session_needs_a_user(world: World) -> None:
    with pytest.raises(MissingTenantContextError):
        async with platform_admin_session(TenantContext(tenant_id=world.tenant_id, user_id=None)):
            pass


async def test_tenant_session_cannot_inherit_platform_flag(world: World) -> None:
    ctx = TenantContext(tenant_id=world.tenant_id, user_id=world.user_id)
    async with tenant_session(ctx) as session:
        flag = (await session.execute(text("SELECT app.platform_admin()"))).scalar_one()
    assert flag is False


# --- decision 5: tenant lookup only through the narrow function ---------------------------


async def test_tenant_lookup_function(rw: asyncpg.Connection) -> None:
    async with rw.transaction():
        gps = await rw.fetchval("SELECT app.tenant_id_for_code('GPS')")
        unknown = await rw.fetchval("SELECT app.tenant_id_for_code('NOPE')")
        rows = await rw.fetchval("SELECT count(*) FROM content.tenant")
    assert isinstance(gps, uuid.UUID)
    assert unknown is None
    assert rows == 0  # the function reveals one id; the table stays hidden


async def test_tenant_code_setting_no_longer_grants_access(rw: asyncpg.Connection) -> None:
    async with rw.transaction():
        await rw.execute("SELECT set_config('app.tenant_code', 'GPS', true)")
        assert await rw.fetchval("SELECT count(*) FROM content.tenant") == 0


async def test_no_role_bypasses_rls(owner: asyncpg.Connection) -> None:
    bypass = await owner.fetch(
        "SELECT rolname FROM pg_roles WHERE rolbypassrls AND rolname IN "
        "('app_owner', 'app_rw', 'keycloak')"
    )
    assert bypass == []
