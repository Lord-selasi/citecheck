"""Row-level security (SPEC §5.6, owner decisions B and C).

M0 acceptance: a session without tenant context reads 0 rows from content.chunk and
activity.query_log. Decision B extends that to every table, shared rows included.
"""

import asyncpg
import pytest

from tests.conftest import new_tenant, set_tenant
from tests.world import ALL_TABLES, SHARED_CAPABLE, World, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


async def count(conn: asyncpg.Connection, table: str) -> int:
    value = await conn.fetchval(f"SELECT count(*) FROM {table}")  # noqa: S608 (fixed list)
    assert isinstance(value, int)
    return value


async def test_world_is_not_vacuous(owner: asyncpg.Connection, world: World) -> None:
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        for table in ALL_TABLES:
            assert await count(owner, table) > 0, f"{table} has no rows for the test"


async def test_no_context_reads_zero_rows_chunk_and_query_log(
    rw: asyncpg.Connection, world: World
) -> None:
    async with rw.transaction():
        assert await count(rw, "content.chunk") == 0
        assert await count(rw, "activity.query_log") == 0


@pytest.mark.parametrize("table", ALL_TABLES)
async def test_no_context_reads_zero_rows_everywhere(
    rw: asyncpg.Connection, world: World, table: str
) -> None:
    async with rw.transaction():
        assert await count(rw, table) == 0


@pytest.mark.parametrize("table", ALL_TABLES)
async def test_empty_context_reads_zero_rows(
    rw: asyncpg.Connection, world: World, table: str
) -> None:
    async with rw.transaction():
        await set_tenant(rw, None)
        assert await count(rw, table) == 0


async def test_context_does_not_survive_the_transaction(
    rw: asyncpg.Connection, world: World
) -> None:
    async with rw.transaction():
        await set_tenant(rw, world.tenant_id)
        assert await count(rw, "activity.query_log") >= 1
    # Same connection, new transaction: what a pooled connection would see next.
    async with rw.transaction():
        assert await count(rw, "activity.query_log") == 0


async def test_shared_chunks_hidden_without_context(rw: asyncpg.Connection, world: World) -> None:
    async with rw.transaction():
        hit = await rw.fetchval(
            "SELECT count(*) FROM content.chunk WHERE id = $1", world.shared_chunk_id
        )
        assert hit == 0


async def test_tenant_sees_own_and_shared_but_not_other_tenant(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    other = await build_world(owner, await new_tenant(owner))
    async with rw.transaction():
        await set_tenant(rw, world.tenant_id)
        ids = {r["id"] for r in await rw.fetch("SELECT id FROM content.chunk")}
        assert world.chunk_id in ids
        assert world.shared_chunk_id in ids
        assert other.shared_chunk_id in ids  # shared docs are national
        assert other.chunk_id not in ids
        queries = {r["id"] for r in await rw.fetch("SELECT id FROM activity.query_log")}
        assert queries == {world.query_id}


@pytest.mark.parametrize("table", sorted(set(ALL_TABLES) - set(SHARED_CAPABLE)))
async def test_other_tenant_rows_invisible(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World, table: str
) -> None:
    other_tenant = await new_tenant(owner)
    async with rw.transaction():
        await set_tenant(rw, other_tenant)
        if table == "content.tenant":
            assert await count(rw, table) == 1  # only itself
        else:
            assert await count(rw, table) == 0


async def test_cannot_insert_into_another_tenant(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    other_tenant = await new_tenant(owner)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await set_tenant(rw, other_tenant)
            await rw.execute(
                """INSERT INTO activity.offline_event (id, tenant_id, user_id, occurred_at, kind)
                   VALUES (gen_random_uuid(), $1, $2, now(), 'search')""",
                world.tenant_id,
                world.user_id,
            )


async def test_unpublished_chunks_hidden_from_officer_sessions(
    owner: asyncpg.Connection, rw: asyncpg.Connection, world: World
) -> None:
    async with owner.transaction():
        await set_tenant(owner, world.tenant_id)
        await owner.execute("SELECT set_config('app.include_unpublished', 'on', true)")
        await owner.execute(
            "UPDATE content.chunk SET status = 'draft' WHERE id = $1", world.chunk_id
        )
    async with rw.transaction():
        await set_tenant(rw, world.tenant_id)
        visible = await rw.fetchval(
            "SELECT count(*) FROM content.chunk WHERE id = $1", world.chunk_id
        )
        assert visible == 0
    async with rw.transaction():
        await set_tenant(rw, world.tenant_id)
        await rw.execute("SELECT set_config('app.include_unpublished', 'on', true)")
        visible = await rw.fetchval(
            "SELECT count(*) FROM content.chunk WHERE id = $1", world.chunk_id
        )
        assert visible == 1


async def test_rls_enabled_and_forced_on_every_table(owner: asyncpg.Connection) -> None:
    rows = await owner.fetch(
        """SELECT n.nspname || '.' || c.relname AS name, c.relrowsecurity, c.relforcerowsecurity
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname IN ('content', 'identity', 'activity', 'audit', 'activity_part')
             AND c.relkind IN ('r', 'p')"""
    )
    assert rows, "no tables found"
    unprotected = [
        r["name"] for r in rows if not (r["relrowsecurity"] and r["relforcerowsecurity"])
    ]
    assert unprotected == []


async def test_every_spec_table_exists(owner: asyncpg.Connection) -> None:
    rows = await owner.fetch(
        """SELECT n.nspname || '.' || c.relname AS name
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname IN ('content', 'identity', 'activity', 'audit')
             AND c.relkind IN ('r', 'p')"""
    )
    assert {r["name"] for r in rows} == set(ALL_TABLES)


async def test_every_table_except_tenant_has_tenant_id(owner: asyncpg.Connection) -> None:
    rows = await owner.fetch(
        """SELECT table_schema || '.' || table_name AS name
           FROM information_schema.columns
           WHERE table_schema IN ('content', 'identity', 'activity', 'audit')
             AND column_name = 'tenant_id'"""
    )
    have = {r["name"] for r in rows}
    assert set(ALL_TABLES) - have == {"content.tenant"}


async def test_officer_session_cannot_unpublish_chunks(
    rw: asyncpg.Connection, world: World
) -> None:
    # Moving a chunk out of `published` needs a curator/ingestion context: the new row
    # must still pass the restrictive chunk_read policy.
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="chunk_read"):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute(
                "UPDATE content.chunk SET status = 'retired' WHERE id = $1", world.chunk_id
            )
