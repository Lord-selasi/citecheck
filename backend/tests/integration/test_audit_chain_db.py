"""Audit chain against Postgres (M0 acceptance: altering one audit row is detected)."""

import asyncio
import re
import uuid

import asyncpg
import pytest

from app.audit.chain import AuditAction, append_audit_event, verify_tenant_chain
from app.core.db import MissingTenantContextError, TenantContext, tenant_session
from tests.conftest import new_tenant, set_tenant

pytestmark = pytest.mark.integration


async def append_n(tenant_id: uuid.UUID, n: int) -> None:
    for i in range(n):
        async with tenant_session(TenantContext(tenant_id=tenant_id, user_id=None)) as s:
            await append_audit_event(
                s,
                action=AuditAction.VIEW_SOURCE,
                actor_role="officer",
                target_type="chunk",
                target_id=f"chunk-{i}",
                detail={"i": i, "path": "Handbook > s.12(3)", "flags": [True, None]},
            )


async def verify(tenant_id: uuid.UUID) -> tuple[bool, int | None, int]:
    async with tenant_session(TenantContext(tenant_id=tenant_id, user_id=None)) as s:
        result = await verify_tenant_chain(s)
    return result.ok, result.first_bad_seq, result.checked


@pytest.fixture
async def tenant(owner: asyncpg.Connection) -> uuid.UUID:
    return await new_tenant(owner)


async def tamper(owner: asyncpg.Connection, tenant_id: uuid.UUID, sql: str) -> None:
    """The attacker here is someone with owner-level DB access, not the app."""
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        await owner.execute(sql, tenant_id)


async def test_chain_round_trips_through_postgres(tenant: uuid.UUID) -> None:
    await append_n(tenant, 5)
    assert await verify(tenant) == (True, None, 5)


async def test_altering_one_row_is_detected(owner: asyncpg.Connection, tenant: uuid.UUID) -> None:
    await append_n(tenant, 5)
    await tamper(
        owner,
        tenant,
        """UPDATE audit.audit_event SET detail = '{"i": 2, "path": "edited"}'
           WHERE tenant_id = $1 AND seq = 3""",
    )
    assert await verify(tenant) == (False, 3, 2)


async def test_altering_timestamp_is_detected(owner: asyncpg.Connection, tenant: uuid.UUID) -> None:
    await append_n(tenant, 3)
    await tamper(
        owner,
        tenant,
        """UPDATE audit.audit_event SET created_at = created_at - interval '1 day'
           WHERE tenant_id = $1 AND seq = 2""",
    )
    ok, bad, _ = await verify(tenant)
    assert (ok, bad) == (False, 2)


async def test_deleting_a_row_is_detected(owner: asyncpg.Connection, tenant: uuid.UUID) -> None:
    await append_n(tenant, 5)
    await tamper(owner, tenant, "DELETE FROM audit.audit_event WHERE tenant_id = $1 AND seq = 2")
    ok, bad, _ = await verify(tenant)
    assert (ok, bad) == (False, 2)


async def test_concurrent_appends_are_gap_free(
    owner: asyncpg.Connection, tenant: uuid.UUID
) -> None:
    async def one(i: int) -> None:
        async with tenant_session(TenantContext(tenant_id=tenant, user_id=None)) as s:
            await append_audit_event(s, action=AuditAction.LOGIN, detail={"i": i})

    await asyncio.gather(*(one(i) for i in range(20)))
    async with owner.transaction():
        await set_tenant(owner, tenant)
        seqs = [
            r["seq"] for r in await owner.fetch("SELECT seq FROM audit.audit_event ORDER BY seq")
        ]
    assert seqs == list(range(1, 21))
    assert await verify(tenant) == (True, None, 20)


async def test_tenants_have_independent_chains(
    owner: asyncpg.Connection, tenant: uuid.UUID
) -> None:
    other = await new_tenant(owner)
    await append_n(tenant, 2)
    await append_n(other, 3)
    assert await verify(tenant) == (True, None, 2)
    assert await verify(other) == (True, None, 3)


async def test_rolled_back_event_leaves_no_gap(tenant: uuid.UUID) -> None:
    with pytest.raises(RuntimeError):
        async with tenant_session(TenantContext(tenant_id=tenant, user_id=None)) as s:
            await append_audit_event(s, action=AuditAction.UPLOAD)
            raise RuntimeError("business action failed")
    await append_n(tenant, 1)
    assert await verify(tenant) == (True, None, 1)


async def test_append_requires_tenant_context(owner: asyncpg.Connection) -> None:
    # Reach under the helper to get a context-free session, as a bug might.
    from app.core import db

    async with db._sessionmaker()() as session, session.begin():
        with pytest.raises(MissingTenantContextError):
            await append_audit_event(session, action=AuditAction.LOGIN)


async def test_audit_action_enum_matches_database(owner: asyncpg.Connection) -> None:
    """The Python enum and the audit_event CHECK constraint list the same actions."""
    definition = await owner.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'audit_event_action_check'"
    )
    in_database = set(re.findall(r"'([a-z_]+)'::text", definition))
    assert in_database == {a.value for a in AuditAction}
