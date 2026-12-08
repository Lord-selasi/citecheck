"""M1.0a (owner, 2026-12-08): no self-grant; auditor and tenant_admin grants need a
second tenant_admin to confirm; every grant and confirmation is audited."""

import uuid
from dataclasses import dataclass

import asyncpg
import pytest

from app.core.ids import uuid7
from tests.conftest import new_tenant, set_tenant
from tests.world import AuditSeq, audit_row

pytestmark = pytest.mark.integration

ROLE_PERMS = {
    "officer": ["ask"],
    "auditor": ["audit.queries.read_original"],
    "tenant_admin": ["roles.assign", "users.invite"],
}


@dataclass(frozen=True)
class Org:
    tenant: uuid.UUID
    roles: dict[str, uuid.UUID]
    admin1: uuid.UUID
    admin2: uuid.UUID
    officer: uuid.UUID
    candidate: uuid.UUID


async def make_user(conn: asyncpg.Connection, tenant: uuid.UUID, name: str) -> uuid.UUID:
    user_id = uuid7()
    await conn.execute(
        """INSERT INTO identity.app_user (id, tenant_id, service_number, display_name, status)
           VALUES ($1, $2, $3, $4, 'active')""",
        user_id,
        tenant,
        f"SN-{name}-{user_id.hex[-6:]}",
        name,
    )
    return user_id


async def next_seq(conn: asyncpg.Connection, tenant: uuid.UUID) -> AuditSeq:
    seq = AuditSeq()
    seq.value = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", tenant
    )
    return seq


async def audit_grant(
    conn: asyncpg.Connection, tenant: uuid.UUID, user: uuid.UUID, role: uuid.UUID
) -> None:
    await audit_row(
        conn, tenant, await next_seq(conn, tenant), "role_change", "user_role", f"{user}:{role}"
    )


@pytest.fixture
async def org(owner: asyncpg.Connection) -> Org:
    tenant = await new_tenant(owner)
    async with owner.transaction():
        await set_tenant(owner, tenant)
        roles = {}
        for name, perms in ROLE_PERMS.items():
            roles[name] = uuid7()
            await owner.execute(
                """INSERT INTO identity.role (id, tenant_id, name, permissions)
                   VALUES ($1, $2, $3, $4)""",
                roles[name],
                tenant,
                name,
                perms,
            )
        admin1 = await make_user(owner, tenant, "admin1")
        admin2 = await make_user(owner, tenant, "admin2")
        officer = await make_user(owner, tenant, "officer")
        candidate = await make_user(owner, tenant, "candidate")
        # Owner-run bootstrap (as a migration or CLI would): two tenant_admins.
        for admin in (admin1, admin2):
            await owner.execute(
                """INSERT INTO identity.user_role (user_id, role_id, bootstrap)
                   VALUES ($1, $2, true)""",
                admin,
                roles["tenant_admin"],
            )
            await audit_grant(owner, tenant, admin, roles["tenant_admin"])
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id) VALUES ($1, $2)",
            officer,
            roles["officer"],
        )
        await audit_grant(owner, tenant, officer, roles["officer"])
    return Org(tenant, roles, admin1, admin2, officer, candidate)


async def act_as(conn: asyncpg.Connection, org: Org, user: uuid.UUID) -> None:
    await set_tenant(conn, org.tenant)
    await conn.execute("SELECT set_config('app.user_id', $1, true)", str(user))


async def grant(
    conn: asyncpg.Connection,
    org: Org,
    actor: uuid.UUID,
    user: uuid.UUID,
    role: str,
    *,
    audit: bool = True,
) -> None:
    await act_as(conn, org, actor)
    await conn.execute(
        "INSERT INTO identity.user_role (user_id, role_id, granted_by) VALUES ($1, $2, $3)",
        user,
        org.roles[role],
        actor,
    )
    if audit:
        await audit_grant(conn, org.tenant, user, org.roles[role])


async def confirm(
    conn: asyncpg.Connection,
    org: Org,
    actor: uuid.UUID,
    user: uuid.UUID,
    role: str,
    *,
    audit: bool = True,
) -> None:
    await act_as(conn, org, actor)
    await conn.execute(
        "UPDATE identity.user_role SET confirmed_by = $3 WHERE user_id = $1 AND role_id = $2",
        user,
        org.roles[role],
        actor,
    )
    if audit:
        await audit_grant(conn, org.tenant, user, org.roles[role])


async def has_role(conn: asyncpg.Connection, org: Org, user: uuid.UUID, role: str) -> bool:
    async with conn.transaction():
        await set_tenant(conn, org.tenant)
        value = await conn.fetchval("SELECT app.user_has_role($1, $2)", user, role)
    assert isinstance(value, bool)
    return value


async def test_tenant_admin_grants_officer_role(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, "officer")
    assert await has_role(rw, org, org.candidate, "officer")


async def test_nobody_can_grant_themselves(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="themselves"):
        async with rw.transaction():
            await grant(rw, org, org.admin1, org.admin1, "auditor")


async def test_granted_by_must_be_the_acting_user(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="acting user"):
        async with rw.transaction():
            await act_as(rw, org, org.officer)
            await rw.execute(
                "INSERT INTO identity.user_role (user_id, role_id, granted_by) VALUES ($1, $2, $3)",
                org.officer,
                org.roles["tenant_admin"],
                org.admin1,  # forged: claims admin1 granted it
            )


async def test_users_without_roles_assign_cannot_grant(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="may not assign"):
        async with rw.transaction():
            await grant(rw, org, org.officer, org.candidate, "officer")


async def test_grant_without_audit_fails_at_commit(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="role_change"):
        async with rw.transaction():
            await grant(rw, org, org.admin1, org.candidate, "officer", audit=False)


async def test_app_cannot_make_bootstrap_grants(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="bootstrap"):
        async with rw.transaction():
            await act_as(rw, org, org.admin1)
            await rw.execute(
                """INSERT INTO identity.user_role (user_id, role_id, granted_by, bootstrap)
                   VALUES ($1, $2, $3, true)""",
                org.candidate,
                org.roles["tenant_admin"],
                org.admin1,
            )


@pytest.mark.parametrize("role", ["auditor", "tenant_admin"])
async def test_sensitive_role_inactive_until_second_admin_confirms(
    rw: asyncpg.Connection, org: Org, role: str
) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, role)
    assert not await has_role(rw, org, org.candidate, role)
    async with rw.transaction():
        await confirm(rw, org, org.admin2, org.candidate, role)
    assert await has_role(rw, org, org.candidate, role)


async def test_grantor_cannot_confirm_own_grant(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, "auditor")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="second tenant_admin"):
        async with rw.transaction():
            await confirm(rw, org, org.admin1, org.candidate, "auditor")


async def test_grantee_cannot_confirm_own_grant(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.admin2, "auditor")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="second tenant_admin"):
        async with rw.transaction():
            await confirm(rw, org, org.admin2, org.admin2, "auditor")


async def test_only_tenant_admin_can_confirm(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, "auditor")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="only a tenant_admin"):
        async with rw.transaction():
            await confirm(rw, org, org.officer, org.candidate, "auditor")


async def test_confirmation_without_audit_fails_at_commit(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, "auditor")
    with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="role_change"):
        async with rw.transaction():
            await confirm(rw, org, org.admin2, org.candidate, "auditor", audit=False)
    assert not await has_role(rw, org, org.candidate, "auditor")


async def test_officer_role_needs_no_confirmation(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await grant(rw, org, org.admin1, org.candidate, "officer")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="does not need confirmation"):
        async with rw.transaction():
            await confirm(rw, org, org.admin2, org.candidate, "officer")


async def test_grant_cannot_be_rewritten(rw: asyncpg.Connection, org: Org) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot be rewritten"):
        async with rw.transaction():
            await act_as(rw, org, org.admin1)
            await rw.execute(
                "UPDATE identity.user_role SET role_id = $2 WHERE user_id = $1",
                org.officer,
                org.roles["tenant_admin"],
            )


async def test_revoke_allowed_extend_refused(rw: asyncpg.Connection, org: Org) -> None:
    async with rw.transaction():
        await act_as(rw, org, org.admin1)
        await rw.execute(
            "UPDATE identity.user_role SET expires_at = now() WHERE user_id = $1", org.officer
        )
        await audit_grant(rw, org.tenant, org.officer, org.roles["officer"])
    assert not await has_role(rw, org, org.officer, "officer")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="cannot be extended"):
        async with rw.transaction():
            await act_as(rw, org, org.admin1)
            await rw.execute(
                "UPDATE identity.user_role SET expires_at = NULL WHERE user_id = $1", org.officer
            )
