"""Collection tree (owner, 2026-12-13; migration 0009).

Folders for organising and browsing. Collections never affect access. Each document sits
in exactly one collection. Curators with documents.decide manage them, and every write is
audited.
"""

import uuid
from dataclasses import dataclass

import asyncpg
import pytest

from app.core.ids import uuid7
from tests.conftest import active_user, new_tenant, set_tenant
from tests.ingest.test_register import grant
from tests.world import AuditSeq, World, audit_row, build_world, make_collection

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Org:
    world: World
    curator: uuid.UUID
    officer: uuid.UUID


@pytest.fixture
async def org(owner: asyncpg.Connection) -> Org:
    world = await build_world(owner, await new_tenant(owner))
    curator = await active_user(owner, world.tenant_id)
    await grant(owner, world.tenant_id, curator, ["documents.decide"])
    return Org(world, curator, world.user_id)


async def act(conn: asyncpg.Connection, org: Org, user: uuid.UUID | None) -> AuditSeq:
    await set_tenant(conn, org.world.tenant_id)
    await conn.execute(
        "SELECT set_config('app.user_id', $1, true)", "" if user is None else str(user)
    )
    seq = AuditSeq()
    seq.value = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1",
        org.world.tenant_id,
    )
    return seq


async def create(
    conn: asyncpg.Connection,
    org: Org,
    user: uuid.UUID,
    name: str,
    parent: uuid.UUID | None = None,
    *,
    audit: bool = True,
) -> uuid.UUID:
    collection_id = uuid7()
    async with conn.transaction():
        seq = await act(conn, org, user)
        if audit:
            await audit_row(
                conn, org.world.tenant_id, seq, "collection_change", "collection",
                str(collection_id),
            )  # fmt: skip
        await conn.execute(
            "INSERT INTO content.collection (id, tenant_id, parent_id, name) "
            "VALUES ($1, $2, $3, $4)",
            collection_id,
            org.world.tenant_id,
            parent,
            name,
        )
    return collection_id


async def test_curator_creates_audited_collections(rw: asyncpg.Connection, org: Org) -> None:
    law = await create(rw, org, org.curator, "Law")
    constitution = await create(rw, org, org.curator, "Constitution", law)
    async with rw.transaction():
        await act(rw, org, org.officer)
        subtree = await rw.fetchval("SELECT app.collection_subtree($1)", law)
    assert set(subtree) == {law, constitution}


async def test_collections_need_documents_decide(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match=r"documents\.decide"):
        await create(rw, org, org.officer, "Law")


async def test_collections_need_audit(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="collection_change"):
        await create(rw, org, org.curator, "Law", audit=False)


async def test_sibling_names_are_unique_ignoring_case(rw: asyncpg.Connection, org: Org) -> None:
    law = await create(rw, org, org.curator, "Law")
    await create(rw, org, org.curator, "Acts", law)
    await create(rw, org, org.curator, "Acts")  # same name, other parent: fine
    with pytest.raises(asyncpg.UniqueViolationError):
        await create(rw, org, org.curator, "ACTS", law)


@pytest.mark.parametrize("name", ["", " Law", "Law > Acts", "Tab\there", "x" * 101])
async def test_bad_collection_names(rw: asyncpg.Connection, org: Org, name: str) -> None:
    with pytest.raises(asyncpg.CheckViolationError):
        await create(rw, org, org.curator, name)


async def test_no_cycles(rw: asyncpg.Connection, org: Org) -> None:
    a = await create(rw, org, org.curator, "A")
    b = await create(rw, org, org.curator, "B", a)
    with pytest.raises(asyncpg.CheckViolationError, match="inside itself"):
        async with rw.transaction():
            seq = await act(rw, org, org.curator)
            await audit_row(rw, org.world.tenant_id, seq, "collection_change", "collection", str(a))
            await rw.execute("UPDATE content.collection SET parent_id = $2 WHERE id = $1", a, b)


async def test_at_most_16_levels(rw: asyncpg.Connection, org: Org) -> None:
    parent = None
    for level in range(16):
        parent = await create(rw, org, org.curator, f"L{level}", parent)
    with pytest.raises(asyncpg.CheckViolationError, match="16 levels"):
        await create(rw, org, org.curator, "L16", parent)


async def test_parent_in_another_tenant_is_refused(
    owner: asyncpg.Connection, rw: asyncpg.Connection, org: Org
) -> None:
    foreign = await make_collection(owner, await new_tenant(owner), "Foreign")
    with pytest.raises(asyncpg.ForeignKeyViolationError, match="not found"):
        await create(rw, org, org.curator, "Child", foreign)


async def test_shared_collections_are_read_only_to_tenants(
    owner: asyncpg.Connection, rw: asyncpg.Connection, org: Org
) -> None:
    shared_id = uuid7()
    async with owner.transaction():
        seq = await act(owner, org, org.curator)
        await owner.execute("SELECT set_config('app.platform_admin', 'true', true)")
        await audit_row(owner, org.world.tenant_id, seq, "platform_admin_write")
        await audit_row(
            owner, org.world.tenant_id, seq, "collection_change", "collection", str(shared_id)
        )
        await owner.execute(
            "INSERT INTO content.collection (id, tenant_id, name) VALUES ($1, NULL, $2)",
            shared_id,
            f"National {shared_id.hex[-6:]}",
        )
    # A tenant may file its own folder under a shared one...
    await create(rw, org, org.curator, "Local notes", shared_id)
    # ...but cannot change the shared one.
    async with rw.transaction():
        seq = await act(rw, org, org.curator)
        await audit_row(
            rw, org.world.tenant_id, seq, "collection_change", "collection", str(shared_id)
        )
        updated = await rw.execute(
            "UPDATE content.collection SET name = 'Renamed' WHERE id = $1", shared_id
        )
    assert updated == "UPDATE 0"


async def move_document(
    conn: asyncpg.Connection, org: Org, user: uuid.UUID, target: uuid.UUID, *, audit: bool
) -> None:
    async with conn.transaction():
        seq = await act(conn, org, user)
        if audit:
            await audit_row(
                conn, org.world.tenant_id, seq, "collection_change", "document",
                str(org.world.document_id),
            )  # fmt: skip
        await conn.execute(
            "UPDATE content.document SET collection_id = $2 WHERE id = $1",
            org.world.document_id,
            target,
        )


async def test_moving_a_document_needs_decide_and_audit(rw: asyncpg.Connection, org: Org) -> None:
    target = await create(rw, org, org.curator, "Handbooks")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match=r"documents\.decide"):
        await move_document(rw, org, org.officer, target, audit=True)
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="collection_change"):
        await move_document(rw, org, org.curator, target, audit=False)
    await move_document(rw, org, org.curator, target, audit=True)


async def test_document_cannot_leave_its_collection_empty(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="collection_required"):
        async with rw.transaction():
            seq = await act(rw, org, org.curator)
            await audit_row(
                rw, org.world.tenant_id, seq, "collection_change", "document",
                str(org.world.document_id),
            )  # fmt: skip
            await rw.execute(
                "UPDATE content.document SET collection_id = NULL WHERE id = $1",
                org.world.document_id,
            )


async def test_document_in_another_tenants_collection_is_refused(
    owner: asyncpg.Connection, rw: asyncpg.Connection, org: Org
) -> None:
    foreign = await make_collection(owner, await new_tenant(owner), "Foreign")
    with pytest.raises(asyncpg.ForeignKeyViolationError, match="not found"):
        await move_document(rw, org, org.curator, foreign, audit=True)


async def test_shared_document_must_be_in_a_shared_collection(
    owner: asyncpg.Connection, org: Org
) -> None:
    tenant_collection = await make_collection(owner, org.world.tenant_id, "Tenant folder")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="another tenant"):
        async with owner.transaction():
            seq = await act(owner, org, org.curator)
            await owner.execute("SELECT set_config('app.platform_admin', 'true', true)")
            await audit_row(owner, org.world.tenant_id, seq, "platform_admin_write")
            await audit_row(
                owner, org.world.tenant_id, seq, "collection_change", "document",
                str(org.world.shared_document_id),
            )  # fmt: skip
            await owner.execute(
                "UPDATE content.document SET collection_id = $2 WHERE id = $1",
                org.world.shared_document_id,
                tenant_collection,
            )


async def test_collections_do_not_open_access(owner: asyncpg.Connection, org: Org) -> None:
    """Seeing a collection never shows a document the reader may not read."""
    t = org.world.tenant_id
    async with owner.transaction():
        seq = await act(owner, org, None)
        # Owner-run change as the ingestion job: sees every audience, so the new row stays
        # visible to the writer; app_owner is exempt from the permission check, not audit.
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        region = uuid7()
        await owner.execute(
            "INSERT INTO identity.unit (id, tenant_id, name) VALUES ($1, $2, 'Region X')",
            region,
            t,
        )
        await audit_row(owner, t, seq, "audience_change", "document", str(org.world.document_id))
        await owner.execute(
            "UPDATE content.document SET audience = 'unit_subtree', audience_unit_id = $2 "
            "WHERE id = $1",
            org.world.document_id,
            region,
        )
        collection = await owner.fetchval(
            "SELECT collection_id FROM content.document WHERE id = $1", org.world.document_id
        )
    async with owner.transaction():
        await act(owner, org, org.officer)
        sees_collection = await owner.fetchval(
            "SELECT count(*) FROM content.collection WHERE id = $1", collection
        )
        docs_in_it = await owner.fetchval(
            "SELECT count(*) FROM content.document WHERE collection_id = $1", collection
        )
    assert sees_collection == 1
    assert docs_in_it == 0
