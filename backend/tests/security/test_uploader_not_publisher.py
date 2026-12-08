"""M1.0e (owner, 2026-12-08): the uploader of a version cannot publish it, in the DB."""

import hashlib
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


async def act_as(
    conn: asyncpg.Connection, world: World, user: uuid.UUID, *, platform: bool = False
) -> None:
    await set_tenant(conn, world.tenant_id)
    await conn.execute(
        "SELECT set_config('app.user_id', $1, true), set_config('app.platform_admin', $2, true)",
        str(user),
        "true" if platform else "false",
    )


async def upload_version(
    conn: asyncpg.Connection, world: World, document_id: uuid.UUID, uploader: uuid.UUID
) -> uuid.UUID:
    version_id = uuid7()
    await conn.execute(
        """INSERT INTO content.document_version (id, document_id, version_label, sha256,
             uploaded_by) VALUES ($1, $2, 'v2', $3, $4)""",
        version_id,
        document_id,
        hashlib.sha256(version_id.bytes).hexdigest(),
        uploader,
    )
    return version_id


async def decide(
    conn: asyncpg.Connection, version_id: uuid.UUID, user: uuid.UUID, decision: str = "publish"
) -> None:
    await conn.execute(
        """INSERT INTO content.approval (id, version_id, stage, decided_by, decision)
           VALUES ($1, $2, 'publish', $3, $4)""",
        uuid7(),
        version_id,
        user,
        decision,
    )


async def test_uploader_cannot_publish_own_version(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        await act_as(rw, world, world.admin_id)
        version_id = await upload_version(rw, world, world.document_id, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="uploader"):
        async with rw.transaction():
            await act_as(rw, world, world.admin_id)
            await decide(rw, version_id, world.admin_id)


async def test_second_person_may_publish(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        await act_as(rw, world, world.admin_id)
        version_id = await upload_version(rw, world, world.document_id, world.admin_id)
    # The approval row itself is accepted; publishing also needs its audit (tested in
    # test_owner_decisions_m0), so check only the four-eyes guard here via 'approve'.
    async with rw.transaction():
        await act_as(rw, world, world.user_id)
        await decide(rw, version_id, world.user_id, "approve")


async def test_cannot_decide_in_someone_elses_name(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        await act_as(rw, world, world.admin_id)
        version_id = await upload_version(rw, world, world.document_id, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="decided_by must be the acting"):
        async with rw.transaction():
            await act_as(rw, world, world.admin_id)
            await decide(rw, version_id, world.user_id)  # claims the other user published


async def test_uploaded_by_must_be_the_acting_user(rw: asyncpg.Connection, world: World) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="uploaded_by must be"):
        async with rw.transaction():
            await act_as(rw, world, world.admin_id)
            await upload_version(rw, world, world.document_id, world.user_id)


async def test_uploaded_by_cannot_be_changed(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        await act_as(rw, world, world.admin_id)
        version_id = await upload_version(rw, world, world.document_id, world.admin_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot be changed"):
        async with rw.transaction():
            await act_as(rw, world, world.admin_id)
            await rw.execute(
                "UPDATE content.document_version SET uploaded_by = $2 WHERE id = $1",
                version_id,
                world.user_id,
            )


async def test_shared_document_exception_while_one_platform_admin(
    rw: asyncpg.Connection, world: World
) -> None:
    """Owner-accepted prototype exception (DECISIONS 2026-12-08); remove before pilot."""
    async with rw.transaction():
        await act_as(rw, world, world.admin_id, platform=True)
        seq = AuditSeq()
        seq.value = await rw.fetchval(
            "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1",
            world.tenant_id,
        )
        await audit_row(rw, world.tenant_id, seq, "platform_admin_write")  # decision 4
        version_id = await upload_version(rw, world, world.shared_document_id, world.admin_id)
        await decide(rw, version_id, world.admin_id, "approve")
        # The guard allows the uploader's own publish decision on shared documents only.
        await rw.execute("SAVEPOINT p")
        await decide(rw, version_id, world.admin_id, "publish")
        await rw.execute("ROLLBACK TO SAVEPOINT p")  # publish audit is tested elsewhere
