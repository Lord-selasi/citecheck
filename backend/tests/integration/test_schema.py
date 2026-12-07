"""Schema behaviour: seeds, tenant inheritance (decision C), partitions and the composite
query_log FK (decision H)."""

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from app.core.ids import uuid7
from tests.conftest import new_tenant, set_tenant
from tests.world import World, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


async def gps_tenant(owner: asyncpg.Connection) -> asyncpg.Record:
    async with owner.transaction():
        gps_id = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
        await set_tenant(owner, gps_id)
        row = await owner.fetchrow("SELECT id, name FROM content.tenant WHERE code = 'GPS'")
    assert row is not None
    return row


# --- seeds ------------------------------------------------------------------------------


async def test_seed_tenant_roles_abbreviations(owner: asyncpg.Connection) -> None:
    gps = await gps_tenant(owner)
    assert gps["name"] == "Ghana Police Service"
    async with owner.transaction():
        await set_tenant(owner, gps["id"])
        roles = {r["name"] for r in await owner.fetch("SELECT name FROM identity.role")}
        abbreviations = {
            r["short_form"]: r["expansion"]
            for r in await owner.fetch("SELECT short_form, expansion FROM content.abbreviation")
        }
        corpus = await owner.fetchval("SELECT max(number) FROM content.corpus_version")
    assert roles == {"officer", "supervisor", "curator", "auditor", "tenant_admin"}
    assert abbreviations == {
        "CID": "Criminal Investigations Department",
        "IGP": "Inspector-General of Police",
        "DCOP": "Deputy Commissioner of Police",
        "MTTD": "Motor Traffic and Transport Department",
        "OCC": "TODO-owner",
    }
    assert corpus == 0


# --- tenant inheritance (decision C) ----------------------------------------------------


async def test_child_inherits_tenant_from_parent(owner: asyncpg.Connection, world: World) -> None:
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        page_tenant = await owner.fetchval(
            "SELECT tenant_id FROM content.page WHERE version_id = $1", world.version_id
        )
        citation_tenant = await owner.fetchval(
            "SELECT tenant_id FROM activity.answer_citation WHERE query_id = $1", world.query_id
        )
    assert page_tenant == world.tenant_id
    assert citation_tenant == world.tenant_id


async def test_shared_document_children_are_shared(owner: asyncpg.Connection, world: World) -> None:
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        tenants = await owner.fetch(
            """SELECT tenant_id FROM content.page WHERE version_id = $1
               UNION ALL SELECT tenant_id FROM content.chunk WHERE version_id = $1""",
            world.shared_version_id,
        )
    assert [r["tenant_id"] for r in tenants] == [None, None]


async def test_mismatched_child_tenant_rejected(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="does not match parent"):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            # Claims the shared version belongs to this tenant: rejected.
            await rw.execute(
                """INSERT INTO content.page (id, version_id, tenant_id, page_no)
                   VALUES ($1, $2, $3, 9)""",
                uuid7(),
                world.shared_version_id,
                world.tenant_id,
            )


async def test_child_of_other_tenants_parent_rejected(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    other = await build_world(owner, await new_tenant(owner))
    with pytest.raises(asyncpg.ForeignKeyViolationError, match="not found"):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute(
                "INSERT INTO identity.device (id, user_id, label) VALUES ($1, $2, 'x')",
                uuid7(),
                other.user_id,
            )


async def test_identity_child_cannot_be_null_tenant(owner: asyncpg.Connection) -> None:
    # A device whose user cannot be found is rejected before NOT NULL even applies.
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        async with owner.transaction():
            await set_tenant(owner, uuid7())
            await owner.execute(
                "INSERT INTO identity.device (id, user_id) VALUES ($1, $2)", uuid7(), uuid7()
            )


# --- query_log partitions and composite FK (decision H) ----------------------------------


async def test_current_and_future_partitions_exist(owner: asyncpg.Connection) -> None:
    names = {
        r["relname"]
        for r in await owner.fetch(
            """SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
               WHERE i.inhparent = 'activity.query_log'::regclass"""
        )
    }
    now = datetime.now(UTC)
    assert f"query_log_y{now:%Y}m{now:%m}" in names
    assert "query_log_default" in names
    assert len(names) >= 13  # this month + 12 ahead + default


async def test_rows_land_in_monthly_partition_not_default(
    owner: asyncpg.Connection, world: World
) -> None:
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        partition = await owner.fetchval(
            "SELECT tableoid::regclass::text FROM activity.query_log WHERE id = $1", world.query_id
        )
    assert partition.startswith("activity_part.query_log_y")


async def test_partition_maintenance_is_idempotent(rw: asyncpg.Connection) -> None:
    async with rw.transaction():
        created = await rw.fetchval("SELECT activity.ensure_query_log_partitions(12)")
    assert created == 0


async def test_citation_needs_matching_query_created_at(
    rw: asyncpg.Connection, world: World
) -> None:
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute(
                """INSERT INTO activity.answer_citation (id, query_id, query_created_at,
                     sentence_index, chunk_id, version_id, quote, quote_match, verified)
                   VALUES ($1, $2, $3, 0, $4, $5, 'q', true, true)""",
                uuid7(),
                world.query_id,
                world.query_created_at + timedelta(seconds=1),
                world.chunk_id,
                world.version_id,
            )


async def test_retention_can_drop_a_partition_after_removing_dependents(
    owner: asyncpg.Connection, world: World
) -> None:
    """Decision H check: the composite FK must not make partition retention impossible.

    Retention (run as app_owner, never app_rw) removes dependents first, then detaches
    the month. Done inside a rolled-back transaction so test data is untouched.
    """
    old = datetime(2000, 1, 15, tzinfo=UTC)
    qid = uuid7()
    tx = owner.transaction()
    await tx.start()
    try:
        await set_tenant(owner, world.tenant_id)
        await owner.execute(
            """CREATE TABLE activity_part.query_log_y2000m01 PARTITION OF activity.query_log
               FOR VALUES FROM ('2000-01-01 00:00+00') TO ('2000-02-01 00:00+00')"""
        )
        await owner.execute(
            """INSERT INTO activity.query_log (id, tenant_id, user_id, created_at, input_mode,
                 outcome) VALUES ($1, $2, $3, $4, 'text', 'refused')""",
            qid,
            world.tenant_id,
            world.user_id,
            old,
        )
        await owner.execute(
            """INSERT INTO activity.feedback (id, query_id, query_created_at, user_id, rating)
               VALUES ($1, $2, $3, $4, 'wrong')""",
            uuid7(),
            qid,
            old,
            world.user_id,
        )
        # With a dependent row the partition cannot be detached (the FK protects logs).
        await owner.execute("SAVEPOINT before_detach")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await owner.execute(
                "ALTER TABLE activity.query_log DETACH PARTITION activity_part.query_log_y2000m01"
            )
        await owner.execute("ROLLBACK TO SAVEPOINT before_detach")
        # Retention removes dependents first, then the month detaches and drops.
        await owner.execute("DELETE FROM activity.feedback WHERE query_id = $1", qid)
        await owner.execute(
            "ALTER TABLE activity.query_log DETACH PARTITION activity_part.query_log_y2000m01"
        )
        await owner.execute("DROP TABLE activity_part.query_log_y2000m01")
    finally:
        await tx.rollback()
