"""Database grants (SPEC §5.6, CLAUDE.md rule 8, owner decision A).

M0 acceptance: app_rw cannot UPDATE or DELETE activity.query_log or audit.audit_event.
Checked two ways: by attempting it, and by inspecting privileges on every table so a new
table can never quietly get UPDATE.
"""

import asyncpg
import pytest

from tests.conftest import new_tenant, set_tenant
from tests.world import World, build_world

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(owner: asyncpg.Connection) -> World:
    return await build_world(owner, await new_tenant(owner))


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE activity.query_log SET outcome = 'refused'",
        "DELETE FROM activity.query_log",
        "UPDATE audit.audit_event SET action = 'login'",
        "DELETE FROM audit.audit_event",
        "UPDATE activity.answer_citation SET verified = true",
        "DELETE FROM activity.answer_citation",
        "UPDATE activity.feedback_review SET status = 'closed'",
        "DELETE FROM activity.feedback_review",
        "TRUNCATE activity.query_log",
        "TRUNCATE audit.audit_event",
    ],
)
async def test_app_rw_cannot_edit_logs(
    rw: asyncpg.Connection, world: World, statement: str
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await set_tenant(rw, world.tenant_id)
            await rw.execute(statement)


async def test_app_rw_cannot_touch_partitions_directly(
    rw: asyncpg.Connection, world: World
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with rw.transaction():
            await rw.fetch("SELECT * FROM activity_part.query_log_default")


async def _privileges(owner: asyncpg.Connection, schemas: tuple[str, ...]) -> list[asyncpg.Record]:
    rows: list[asyncpg.Record] = await owner.fetch(
        """SELECT n.nspname || '.' || c.relname AS name,
                  has_table_privilege('app_rw', c.oid, 'SELECT') AS can_select,
                  has_table_privilege('app_rw', c.oid, 'INSERT') AS can_insert,
                  has_table_privilege('app_rw', c.oid, 'UPDATE') AS can_update,
                  has_table_privilege('app_rw', c.oid, 'DELETE') AS can_delete,
                  has_table_privilege('app_rw', c.oid, 'TRUNCATE') AS can_truncate
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'p')""",
        list(schemas),
    )
    return rows


async def test_no_update_delete_truncate_on_any_log_table(owner: asyncpg.Connection) -> None:
    rows = await _privileges(owner, ("activity", "audit"))
    assert rows
    # query_log: column-level SELECT only (no original text); investigation_read: none.
    special = {"activity.query_log", "activity.investigation_read"}
    for r in rows:
        if r["name"] not in special:
            assert r["can_select"] and r["can_insert"], r["name"]
        assert not r["can_update"], f"app_rw may UPDATE {r['name']}"
        assert not r["can_delete"], f"app_rw may DELETE {r['name']}"
        assert not r["can_truncate"], f"app_rw may TRUNCATE {r['name']}"


async def test_no_delete_anywhere(owner: asyncpg.Connection) -> None:
    rows = await _privileges(owner, ("content", "identity", "activity", "audit"))
    assert [r["name"] for r in rows if r["can_delete"] or r["can_truncate"]] == []


async def test_content_and_identity_updatable(owner: asyncpg.Connection) -> None:
    rows = await _privileges(owner, ("content", "identity"))
    assert all(r["can_update"] for r in rows)


async def test_future_tables_inherit_append_only_grants(owner: asyncpg.Connection) -> None:
    # Default privileges: a table added to activity/audit later must not get UPDATE.
    tx = owner.transaction()
    await tx.start()
    try:
        await owner.execute("CREATE TABLE activity.zz_probe (id int)")
        await owner.execute("CREATE TABLE audit.zz_probe (id int)")
        row = await owner.fetchrow(
            """SELECT has_table_privilege('app_rw', 'activity.zz_probe', 'UPDATE') AS a,
                      has_table_privilege('app_rw', 'audit.zz_probe', 'UPDATE') AS b,
                      has_table_privilege('app_rw', 'activity.zz_probe', 'INSERT') AS c"""
        )
        assert row is not None
        assert (row["a"], row["b"], row["c"]) == (False, False, True)
    finally:
        await tx.rollback()  # the probe tables never exist outside this test


async def test_app_rw_role_attributes(owner: asyncpg.Connection) -> None:
    row = await owner.fetchrow(
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles "
        "WHERE rolname = 'app_rw'"
    )
    assert row is not None
    assert not any(row.values())


async def test_app_rw_owns_nothing(owner: asyncpg.Connection) -> None:
    owned = await owner.fetchval(
        """SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE pg_get_userbyid(c.relowner) = 'app_rw'"""
    )
    assert owned == 0
