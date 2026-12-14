"""M1.0g (owner, 2026-12-11): document audience, clearance and unit transfers.

Rule 3: read filter = tenant + published + classification <= clearance + audience.
Rule 10: unit-only documents never leak (no rows, titles, sections or counts).
Rule 11: a unit transfer ends access to the old unit's documents at once, bumps
access_epoch (caches, offline packs) and is audited.
"""

import uuid
from dataclasses import dataclass

import asyncpg
import pytest

from app.core.ids import uuid7
from tests.conftest import new_tenant, set_tenant
from tests.world import AuditSeq, World, audit_row, build_world, document_tree

pytestmark = pytest.mark.integration

# Each table that carries document text or titles, with how to find the unit document's rows
# ($1 is the document, version or chunk id, per BY_ID below).
TREE_QUERIES = {
    "content.document": "SELECT count(*) FROM content.document WHERE id = $1",
    "content.document_version": (
        "SELECT count(*) FROM content.document_version WHERE document_id = $1"
    ),
    "content.page": "SELECT count(*) FROM content.page WHERE version_id = $1",
    "content.section": "SELECT count(*) FROM content.section WHERE version_id = $1",
    "content.chunk": "SELECT count(*) FROM content.chunk WHERE version_id = $1",
    "content.chunk_enrichment": (
        "SELECT count(*) FROM content.chunk_enrichment WHERE chunk_id = $1"
    ),
    "content.ocr_correction": (
        "SELECT count(*) FROM content.ocr_correction o JOIN content.page p ON p.id = o.page_id "
        "WHERE p.version_id = $1"
    ),
    "content.ingestion_job": "SELECT count(*) FROM content.ingestion_job WHERE version_id = $1",
    "content.approval": "SELECT count(*) FROM content.approval WHERE version_id = $1",
}


BY_DOCUMENT = {"content.document", "content.document_version"}
BY_CHUNK = {"content.chunk_enrichment"}


@dataclass(frozen=True)
class Scene:
    world: World
    hq_unit: uuid.UUID
    region_a: uuid.UUID
    district_a1: uuid.UUID
    region_b: uuid.UUID
    a1_officer: uuid.UUID
    b_officer: uuid.UUID
    cleared_officer: uuid.UUID  # HQ, clearance 'restricted'
    invited_a1: uuid.UUID  # in A1 but not active
    curator: uuid.UUID  # documents.decide, in Region A
    unit_doc: uuid.UUID
    unit_version: uuid.UUID
    unit_chunk: uuid.UUID
    restricted_doc: uuid.UUID


async def next_seq(conn: asyncpg.Connection, tenant: uuid.UUID) -> AuditSeq:
    seq = AuditSeq()
    seq.value = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", tenant
    )
    return seq


async def add_unit(
    conn: asyncpg.Connection, tenant: uuid.UUID, parent: uuid.UUID | None, name: str
) -> uuid.UUID:
    unit_id = uuid7()
    await conn.execute(
        "INSERT INTO identity.unit (id, tenant_id, parent_id, name) VALUES ($1, $2, $3, $4)",
        unit_id,
        tenant,
        parent,
        name,
    )
    return unit_id


async def add_user(
    conn: asyncpg.Connection,
    tenant: uuid.UUID,
    unit: uuid.UUID,
    *,
    status: str = "active",
    clearance: str = "public",
) -> uuid.UUID:
    user_id = uuid7()
    await conn.execute(
        """INSERT INTO identity.app_user (id, tenant_id, service_number, display_name,
             unit_id, status, clearance)
           VALUES ($1, $2, $3, 'Officer', $4, $5::identity.user_status,
             $6::content.classification)""",
        user_id,
        tenant,
        "S" + user_id.hex[-10:],
        unit,
        status,
        clearance,
    )
    return user_id


@pytest.fixture
async def scene(owner: asyncpg.Connection) -> Scene:
    world = await build_world(owner, await new_tenant(owner))
    t = world.tenant_id
    async with owner.transaction():
        await set_tenant(owner, t)
        await owner.execute(
            "SELECT set_config('app.user_id', $1, true), "
            "set_config('app.include_unpublished', 'on', true)",
            str(world.user_id),
        )
        seq = await next_seq(owner, t)
        hq = await owner.fetchval(
            "SELECT unit_id FROM identity.app_user WHERE id = $1", world.user_id
        )
        region_a = await add_unit(owner, t, hq, "Region A")
        district_a1 = await add_unit(owner, t, region_a, "District A1")
        region_b = await add_unit(owner, t, hq, "Region B")
        a1_officer = await add_user(owner, t, district_a1)
        b_officer = await add_user(owner, t, region_b)
        cleared = await add_user(owner, t, hq, clearance="restricted")
        invited = await add_user(owner, t, district_a1, status="invited")
        curator = await add_user(owner, t, region_a)
        role_id = uuid7()
        await owner.execute(
            """INSERT INTO identity.role (id, tenant_id, name, permissions)
               VALUES ($1, $2, 'curator', '{documents.decide}')""",
            role_id,
            t,
        )
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id) VALUES ($1, $2)", curator, role_id
        )
        await audit_row(owner, t, seq, "role_change", "user_role", f"{curator}:{role_id}")
        # Built and published by someone who can read both documents (the filter applies
        # to the builder too); uploaded by the admin, so four-eyes holds.
        builder = await add_user(owner, t, region_a, clearance="restricted")
        await owner.execute("SELECT set_config('app.user_id', $1, true)", str(builder))
        unit_doc, unit_version, unit_chunk, _ = await document_tree(
            owner,
            t,
            t,
            seq,
            builder,
            "Region A order",
            world.admin_id,
            audience_unit_id=region_a,
        )
        restricted_doc, _, _, _ = await document_tree(
            owner,
            t,
            t,
            seq,
            builder,
            "Restricted circular",
            world.admin_id,
            classification="restricted",
        )
    return Scene(
        world, hq, region_a, district_a1, region_b, a1_officer, b_officer, cleared,
        invited, curator, unit_doc, unit_version, unit_chunk, restricted_doc,
    )  # fmt: skip


async def act(
    conn: asyncpg.Connection,
    tenant: uuid.UUID,
    user: uuid.UUID | None,
    *,
    job: str = "",
) -> None:
    await set_tenant(conn, tenant)
    await conn.execute(
        "SELECT set_config('app.user_id', $1, true), set_config('app.system_job', $2, true)",
        "" if user is None else str(user),
        job,
    )


async def tree_counts(
    conn: asyncpg.Connection, scene: Scene, user: uuid.UUID | None, *, job: str = ""
) -> dict[str, int]:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, user, job=job)
        counts = {}
        for table, sql in TREE_QUERIES.items():
            key = (
                scene.unit_doc
                if table in BY_DOCUMENT
                else scene.unit_chunk
                if table in BY_CHUNK
                else scene.unit_version
            )
            counts[table] = await conn.fetchval(sql, key)
        return counts


async def sees_document(
    conn: asyncpg.Connection, scene: Scene, user: uuid.UUID | None, doc: uuid.UUID
) -> bool:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, user)
        found: int = await conn.fetchval("SELECT count(*) FROM content.document WHERE id = $1", doc)
    return found == 1


# ---- rule 3: the filter --------------------------------------------------------------


@pytest.mark.parametrize("who", ["a1_officer", "curator"])
async def test_unit_subtree_members_see_whole_tree(
    rw: asyncpg.Connection, scene: Scene, who: str
) -> None:
    counts = await tree_counts(rw, scene, getattr(scene, who))
    assert all(n > 0 for n in counts.values()), counts


@pytest.mark.parametrize("who", ["b_officer", "hq_user", "invited_a1", "cleared_officer"])
async def test_outside_unit_sees_nothing_in_any_table(
    rw: asyncpg.Connection, scene: Scene, who: str
) -> None:
    # HQ is the parent of Region A, not inside its subtree: parents do not see down.
    user = scene.world.user_id if who == "hq_user" else getattr(scene, who)
    counts = await tree_counts(rw, scene, user)
    assert counts == dict.fromkeys(TREE_QUERIES, 0)


async def test_search_and_counts_do_not_reveal_unit_documents(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    """Refusals list the closest sections from search; those must exclude hidden ones."""

    async def search(user: uuid.UUID) -> tuple[set[uuid.UUID], int, set[str]]:
        async with rw.transaction():
            await act(rw, scene.world.tenant_id, user)
            ids = {
                r["id"]
                for r in await rw.fetch(
                    "SELECT id FROM content.chunk "
                    "WHERE tsv @@ plainto_tsquery('english', 'arrested')"
                )
            }
            total = await rw.fetchval("SELECT count(*) FROM content.chunk")
            titles = {r["title"] for r in await rw.fetch("SELECT title FROM content.document")}
        return ids, total, titles

    inside_ids, inside_total, inside_titles = await search(scene.a1_officer)
    outside_ids, outside_total, outside_titles = await search(scene.b_officer)
    assert scene.unit_chunk in inside_ids
    assert scene.unit_chunk not in outside_ids
    assert "Region A order" in inside_titles
    assert "Region A order" not in outside_titles
    assert outside_total < inside_total


async def test_clearance_limits_classification(rw: asyncpg.Connection, scene: Scene) -> None:
    assert not await sees_document(rw, scene, scene.b_officer, scene.restricted_doc)
    assert await sees_document(rw, scene, scene.cleared_officer, scene.restricted_doc)
    # Tenant-wide public documents stay visible to everyone active.
    assert await sees_document(rw, scene, scene.b_officer, scene.world.document_id)


async def test_inactive_user_sees_no_documents(rw: asyncpg.Connection, scene: Scene) -> None:
    assert not await sees_document(rw, scene, scene.invited_a1, scene.world.document_id)


async def test_no_user_and_no_job_sees_only_public_tenant_wide(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    assert await sees_document(rw, scene, None, scene.world.document_id)
    assert not await sees_document(rw, scene, None, scene.unit_doc)
    assert not await sees_document(rw, scene, None, scene.restricted_doc)


async def test_named_system_job_sees_all_audiences(rw: asyncpg.Connection, scene: Scene) -> None:
    counts = await tree_counts(rw, scene, None, job="ingestion")
    assert counts["content.document"] == 1
    assert counts["content.page"] == 1


async def test_system_job_setting_is_ignored_with_a_user(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    counts = await tree_counts(rw, scene, scene.b_officer, job="ingestion")
    assert counts == dict.fromkeys(TREE_QUERIES, 0)


# ---- audience changes ----------------------------------------------------------------


async def change_audience(
    conn: asyncpg.Connection, scene: Scene, user: uuid.UUID, *, audit: bool
) -> None:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, user)
        if audit:
            seq = await next_seq(conn, scene.world.tenant_id)
            await audit_row(
                conn, scene.world.tenant_id, seq, "audience_change", "document",
                str(scene.unit_doc),
            )  # fmt: skip
        await conn.execute(
            "UPDATE content.document SET audience = 'tenant', audience_unit_id = NULL "
            "WHERE id = $1",
            scene.unit_doc,
        )


async def test_audience_change_needs_documents_decide(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match=r"documents\.decide"):
        await change_audience(rw, scene, scene.a1_officer, audit=True)


async def test_audience_change_needs_audit(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="audience_change"):
        await change_audience(rw, scene, scene.curator, audit=False)


async def test_audited_audience_change_by_curator_applies_at_once(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    assert not await sees_document(rw, scene, scene.b_officer, scene.unit_doc)
    await change_audience(rw, scene, scene.curator, audit=True)
    assert await sees_document(rw, scene, scene.b_officer, scene.unit_doc)


async def test_shared_documents_cannot_be_unit_only(owner: asyncpg.Connection) -> None:
    world = await build_world(owner, await new_tenant(owner))
    with pytest.raises(asyncpg.CheckViolationError, match="shared_audience"):
        async with owner.transaction():
            await act(owner, world.tenant_id, world.user_id, job="")
            unit = await owner.fetchval(
                "SELECT unit_id FROM identity.app_user WHERE id = $1", world.user_id
            )
            await owner.execute("SELECT set_config('app.platform_admin', 'true', true)")
            await owner.execute(
                "UPDATE content.document SET audience = 'unit_subtree', audience_unit_id = $2 "
                "WHERE id = $1",
                world.shared_document_id,
                unit,
            )


async def test_audience_unit_must_be_in_the_tenant(
    owner: asyncpg.Connection, rw: asyncpg.Connection, scene: Scene
) -> None:
    other = await build_world(owner, await new_tenant(owner))
    async with owner.transaction():
        await set_tenant(owner, other.tenant_id)
        foreign_unit = await owner.fetchval(
            "SELECT unit_id FROM identity.app_user WHERE id = $1", other.user_id
        )
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="not in this tenant"):
        async with rw.transaction():
            await act(rw, scene.world.tenant_id, scene.curator)
            await rw.execute(
                "UPDATE content.document SET audience = 'unit_subtree', audience_unit_id = $2 "
                "WHERE id = $1",
                scene.world.document_id,
                foreign_unit,
            )


# ---- explicitly added audience units (owner, 2026-12-13) ------------------------------


async def set_added_units(
    conn: asyncpg.Connection,
    scene: Scene,
    user: uuid.UUID,
    units: list[uuid.UUID],
    *,
    doc: uuid.UUID | None = None,
    audit: bool = True,
) -> None:
    target = scene.unit_doc if doc is None else doc
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, user)
        if audit:
            seq = await next_seq(conn, scene.world.tenant_id)
            await audit_row(
                conn, scene.world.tenant_id, seq, "audience_change", "document", str(target)
            )
        await conn.execute(
            "UPDATE content.document SET audience_added_unit_ids = $2 WHERE id = $1",
            target,
            units,
        )


async def test_added_hq_sees_document_but_not_hq_subtree(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    hq_user = scene.world.user_id
    assert not await sees_document(rw, scene, hq_user, scene.unit_doc)
    await set_added_units(rw, scene, scene.curator, [scene.hq_unit])
    counts = await tree_counts(rw, scene, hq_user)
    assert all(n > 0 for n in counts.values()), counts
    # Region B sits under HQ: adding HQ grants HQ's own members, not everyone below it.
    assert await tree_counts(rw, scene, scene.b_officer) == dict.fromkeys(TREE_QUERIES, 0)
    # The owning unit's subtree keeps its access.
    assert await sees_document(rw, scene, scene.a1_officer, scene.unit_doc)


async def test_removing_an_added_unit_ends_access(rw: asyncpg.Connection, scene: Scene) -> None:
    await set_added_units(rw, scene, scene.curator, [scene.hq_unit, scene.region_b])
    assert await sees_document(rw, scene, scene.b_officer, scene.unit_doc)
    await set_added_units(rw, scene, scene.curator, [scene.hq_unit])
    assert not await sees_document(rw, scene, scene.b_officer, scene.unit_doc)


async def test_adding_units_needs_documents_decide(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match=r"documents\.decide"):
        await set_added_units(rw, scene, scene.a1_officer, [scene.hq_unit])


async def test_adding_units_needs_audit(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="audience_change"):
        await set_added_units(rw, scene, scene.curator, [scene.hq_unit], audit=False)


async def test_added_units_only_on_unit_documents(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="added_units"):
        await set_added_units(
            rw, scene, scene.curator, [scene.hq_unit], doc=scene.world.document_id
        )


async def test_added_units_must_be_in_the_tenant(
    owner: asyncpg.Connection, rw: asyncpg.Connection, scene: Scene
) -> None:
    other = await build_world(owner, await new_tenant(owner))
    async with owner.transaction():
        await set_tenant(owner, other.tenant_id)
        foreign_unit = await owner.fetchval(
            "SELECT unit_id FROM identity.app_user WHERE id = $1", other.user_id
        )
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="not in this tenant"):
        await set_added_units(rw, scene, scene.curator, [foreign_unit])


async def test_added_units_follow_clearance(rw: asyncpg.Connection, scene: Scene) -> None:
    """An added unit widens the audience; it never lowers the classification bar."""
    await change_clearance(rw, scene, scene.world.admin_id, scene.curator)
    async with rw.transaction():
        await act(rw, scene.world.tenant_id, scene.curator)
        seq = await next_seq(rw, scene.world.tenant_id)
        await audit_row(
            rw, scene.world.tenant_id, seq, "audience_change", "document", str(scene.unit_doc)
        )
        await rw.execute(
            "UPDATE content.document SET classification = 'restricted', "
            "audience_added_unit_ids = $2 WHERE id = $1",
            scene.unit_doc,
            [scene.region_b],
        )
    assert not await sees_document(rw, scene, scene.b_officer, scene.unit_doc)


# ---- rule 11: unit transfers and clearance -------------------------------------------


async def transfer(
    conn: asyncpg.Connection,
    scene: Scene,
    actor: uuid.UUID | None,
    target: uuid.UUID,
    unit: uuid.UUID,
    *,
    audit: bool = True,
    job: str = "",
) -> None:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, actor, job=job)
        if audit:
            seq = await next_seq(conn, scene.world.tenant_id)
            await audit_row(conn, scene.world.tenant_id, seq, "unit_transfer", "user", str(target))
        await conn.execute("UPDATE identity.app_user SET unit_id = $2 WHERE id = $1", target, unit)


async def epoch(conn: asyncpg.Connection, scene: Scene, user: uuid.UUID) -> int:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, None)
        value: int = await conn.fetchval(
            "SELECT access_epoch FROM identity.app_user WHERE id = $1", user
        )
    return value


async def test_transfer_ends_access_immediately_and_bumps_epoch(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    assert await sees_document(rw, scene, scene.a1_officer, scene.unit_doc)
    before = await epoch(rw, scene, scene.a1_officer)
    await transfer(rw, scene, scene.world.admin_id, scene.a1_officer, scene.region_b)
    assert not await sees_document(rw, scene, scene.a1_officer, scene.unit_doc)
    assert await epoch(rw, scene, scene.a1_officer) == before + 1


async def test_transfer_needs_audit(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="unit_transfer"):
        await transfer(
            rw, scene, scene.world.admin_id, scene.a1_officer, scene.region_b, audit=False
        )


async def holder_of(owner: asyncpg.Connection, scene: Scene, permission: str) -> uuid.UUID:
    """An active HQ user whose only permission is `permission`."""
    t = scene.world.tenant_id
    async with owner.transaction():
        await act(owner, t, None)
        user = await add_user(owner, t, scene.hq_unit)
        role_id = uuid7()
        await owner.execute(
            "INSERT INTO identity.role (id, tenant_id, name, permissions) VALUES ($1, $2, $3, $4)",
            role_id,
            t,
            "supervisor",  # role names are a fixed list; unused in this scene
            [permission],
        )
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id) VALUES ($1, $2)", user, role_id
        )
        await audit_row(
            owner, t, await next_seq(owner, t), "role_change", "user_role", f"{user}:{role_id}"
        )
    return user


async def test_transfer_needs_units_transfer(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not transfer"):
        await transfer(rw, scene, scene.curator, scene.a1_officer, scene.region_b)


async def test_roles_assign_alone_cannot_transfer(
    owner: asyncpg.Connection, rw: asyncpg.Connection, scene: Scene
) -> None:
    assigner = await holder_of(owner, scene, "roles.assign")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not transfer"):
        await transfer(rw, scene, assigner, scene.a1_officer, scene.region_b)


async def test_units_transfer_alone_may_transfer_but_not_change_clearance(
    owner: asyncpg.Connection, rw: asyncpg.Connection, scene: Scene
) -> None:
    mover = await holder_of(owner, scene, "units.transfer")
    await transfer(rw, scene, mover, scene.a1_officer, scene.region_b)
    assert not await sees_document(rw, scene, scene.a1_officer, scene.unit_doc)
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not change clearance"):
        await change_clearance(rw, scene, mover, scene.b_officer)


async def test_nobody_transfers_themselves(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="their own"):
        await transfer(rw, scene, scene.world.admin_id, scene.world.admin_id, scene.region_a)


async def test_hr_roster_job_may_transfer(rw: asyncpg.Connection, scene: Scene) -> None:
    await transfer(rw, scene, None, scene.a1_officer, scene.region_b, job="hr_roster_check")
    assert not await sees_document(rw, scene, scene.a1_officer, scene.unit_doc)


async def test_other_jobs_may_not_transfer(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="HR roster"):
        await transfer(rw, scene, None, scene.a1_officer, scene.region_b, job="ingestion")


async def change_clearance(
    conn: asyncpg.Connection,
    scene: Scene,
    actor: uuid.UUID | None,
    target: uuid.UUID,
    *,
    audit: bool = True,
    job: str = "",
) -> None:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, actor, job=job)
        if audit:
            seq = await next_seq(conn, scene.world.tenant_id)
            await audit_row(
                conn, scene.world.tenant_id, seq, "clearance_change", "user", str(target)
            )
        await conn.execute(
            "UPDATE identity.app_user SET clearance = 'restricted' WHERE id = $1", target
        )


async def test_clearance_change_is_audited_and_applies(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="clearance_change"):
        await change_clearance(rw, scene, scene.world.admin_id, scene.b_officer, audit=False)
    await change_clearance(rw, scene, scene.world.admin_id, scene.b_officer)
    assert await sees_document(rw, scene, scene.b_officer, scene.restricted_doc)


async def test_hr_roster_job_cannot_change_clearance(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="HR roster"):
        await change_clearance(rw, scene, None, scene.b_officer, job="hr_roster_check")


async def test_access_epoch_is_set_only_by_the_database(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="access_epoch"):
        async with rw.transaction():
            await act(rw, scene.world.tenant_id, scene.world.admin_id)
            await rw.execute(
                "UPDATE identity.app_user SET access_epoch = access_epoch + 5 WHERE id = $1",
                scene.b_officer,
            )


async def test_new_users_start_with_public_clearance(rw: asyncpg.Connection, scene: Scene) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="public clearance"):
        async with rw.transaction():
            await act(rw, scene.world.tenant_id, scene.world.admin_id)
            await add_user(rw, scene.world.tenant_id, scene.hq_unit, clearance="confidential")


async def test_seeded_tenant_admin_role_has_units_transfer(owner: asyncpg.Connection) -> None:
    async with owner.transaction():
        gps = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
        await set_tenant(owner, gps)
        permissions = await owner.fetchval(
            "SELECT permissions FROM identity.role WHERE tenant_id = $1 AND name = 'tenant_admin'",
            gps,
        )
    assert "units.transfer" in permissions
    assert "roles.assign" in permissions


async def test_curator_cannot_classify_above_own_clearance(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    # The new row must stay visible to the person writing it (row security on UPDATE).
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        async with rw.transaction():
            await act(rw, scene.world.tenant_id, scene.curator)
            seq = await next_seq(rw, scene.world.tenant_id)
            await audit_row(
                rw, scene.world.tenant_id, seq, "audience_change", "document",
                str(scene.unit_doc),
            )  # fmt: skip
            await rw.execute(
                "UPDATE content.document SET classification = 'restricted' WHERE id = $1",
                scene.unit_doc,
            )


# ---- subtree grants (owner, 2026-12-13) ---------------------------------------------


async def set_subtree_units(
    conn: asyncpg.Connection, scene: Scene, user: uuid.UUID, units: list[uuid.UUID], *, audit: bool
) -> None:
    async with conn.transaction():
        await act(conn, scene.world.tenant_id, user)
        if audit:
            seq = await next_seq(conn, scene.world.tenant_id)
            await audit_row(
                conn, scene.world.tenant_id, seq, "audience_change", "document",
                str(scene.unit_doc),
            )  # fmt: skip
        await conn.execute(
            "UPDATE content.document SET audience_added_subtree_unit_ids = $2 WHERE id = $1",
            scene.unit_doc,
            units,
        )


async def test_subtree_grant_covers_units_below(
    owner: asyncpg.Connection, rw: asyncpg.Connection, scene: Scene
) -> None:
    async with owner.transaction():
        await act(owner, scene.world.tenant_id, None)
        district_b1 = await add_unit(owner, scene.world.tenant_id, scene.region_b, "District B1")
        b1_officer = await add_user(owner, scene.world.tenant_id, district_b1)
    await set_added_units(rw, scene, scene.curator, [scene.region_b])
    assert await sees_document(rw, scene, scene.b_officer, scene.unit_doc)
    assert not await sees_document(rw, scene, b1_officer, scene.unit_doc)
    # Same unit as a subtree grant instead: District B1 now sees it too.
    async with rw.transaction():
        await act(rw, scene.world.tenant_id, scene.curator)
        seq = await next_seq(rw, scene.world.tenant_id)
        await audit_row(
            rw, scene.world.tenant_id, seq, "audience_change", "document", str(scene.unit_doc)
        )
        await rw.execute(
            "UPDATE content.document SET audience_added_unit_ids = '{}', "
            "audience_added_subtree_unit_ids = $2 WHERE id = $1",
            scene.unit_doc,
            [scene.region_b],
        )
    assert await sees_document(rw, scene, b1_officer, scene.unit_doc)
    assert not await sees_document(rw, scene, scene.world.user_id, scene.unit_doc)  # HQ


async def test_hq_subtree_grant_is_whole_tenant_and_needs_decide_and_audit(
    rw: asyncpg.Connection, scene: Scene
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match=r"documents\.decide"):
        await set_subtree_units(rw, scene, scene.a1_officer, [scene.hq_unit], audit=True)
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="audience_change"):
        await set_subtree_units(rw, scene, scene.curator, [scene.hq_unit], audit=False)
    await set_subtree_units(rw, scene, scene.curator, [scene.hq_unit], audit=True)
    for user in (scene.world.user_id, scene.b_officer, scene.a1_officer):
        assert await sees_document(rw, scene, user, scene.unit_doc)
    # Classification still applies.
    assert not await sees_document(rw, scene, scene.invited_a1, scene.unit_doc)


async def test_unit_cannot_be_in_both_added_lists(rw: asyncpg.Connection, scene: Scene) -> None:
    await set_added_units(rw, scene, scene.curator, [scene.region_b])
    with pytest.raises(asyncpg.CheckViolationError, match="added_units"):
        await set_subtree_units(rw, scene, scene.curator, [scene.region_b], audit=True)
