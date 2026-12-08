"""M1.0a (owner, 2026-12-08): no self-grant; auditor/tenant_admin grants need a second
tenant_admin to confirm; every grant and confirmation is audited.

- identity.user_role gains confirmed_by, confirmed_at and bootstrap.
- A grant is made by the acting user (app.user_id), who must hold roles.assign, and never
  for themselves. auditor and tenant_admin grants are inactive until a different
  tenant_admin (not the grantor, not the grantee) confirms them.
- bootstrap = true (effective without confirmation) only from an owner-run migration or
  CLI command connected as app_owner; that is how the first tenant_admins exist.
- Grants are immutable apart from confirmation (once) and revocation (expires_at may only
  move earlier). Extending a role means a new, confirmed grant.
- Every insert or update of user_role needs a `role_change` audit_event for
  "<user_id>:<role_id>" in the same transaction (checked at commit).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
-- ---------------------------------------------------------------------------------------
-- Shared helpers for permission checks inside the database (used by 0003-0006).
-- They run as the invoker, so RLS limits them to the current tenant.
-- ---------------------------------------------------------------------------------------
CREATE FUNCTION app.acting_user() RETURNS uuid
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT nullif(current_setting('app.user_id', true), '')::uuid
$$;

ALTER TABLE identity.user_role
  ADD COLUMN confirmed_by uuid REFERENCES identity.app_user(id),
  ADD COLUMN confirmed_at timestamptz,
  ADD COLUMN bootstrap boolean NOT NULL DEFAULT false;

-- Roles that need a second tenant_admin's confirmation before they take effect.
CREATE FUNCTION app.role_needs_confirmation(p_role_name text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT p_role_name IN ('auditor', 'tenant_admin')
$$;

CREATE FUNCTION app.user_has_role(p_user uuid, p_role text) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1
    FROM identity.user_role ur
    JOIN identity.role r ON r.id = ur.role_id
    JOIN identity.app_user u ON u.id = ur.user_id
    WHERE ur.user_id = p_user AND r.name = p_role AND u.status = 'active'
      AND (ur.expires_at IS NULL OR ur.expires_at > now())
      AND (NOT app.role_needs_confirmation(r.name) OR ur.confirmed_by IS NOT NULL OR ur.bootstrap)
  )
$$;

CREATE FUNCTION app.user_has_permission(p_user uuid, p_permission text) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1
    FROM identity.user_role ur
    JOIN identity.role r ON r.id = ur.role_id
    JOIN identity.app_user u ON u.id = ur.user_id
    WHERE ur.user_id = p_user AND p_permission = ANY (r.permissions) AND u.status = 'active'
      AND (ur.expires_at IS NULL OR ur.expires_at > now())
      AND (NOT app.role_needs_confirmation(r.name) OR ur.confirmed_by IS NOT NULL OR ur.bootstrap)
  )
$$;

-- ---------------------------------------------------------------------------------------
-- Grant guard.
-- ---------------------------------------------------------------------------------------
CREATE FUNCTION app.user_role_insert_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
BEGIN
  NEW.confirmed_by := NULL;
  NEW.confirmed_at := NULL;
  NEW.granted_at := now();
  -- Owner-run migration or CLI (connected as app_owner): the only way to bootstrap.
  IF current_user = 'app_owner' THEN
    RETURN NEW;
  END IF;
  IF NEW.bootstrap THEN
    RAISE EXCEPTION 'bootstrap grants are made only by an owner-run migration or CLI'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF actor IS NULL OR NEW.granted_by IS DISTINCT FROM actor THEN
    RAISE EXCEPTION 'granted_by must be the acting user' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.user_id = actor THEN
    RAISE EXCEPTION 'nobody can assign a role to themselves'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT app.user_has_permission(actor, 'roles.assign') THEN
    RAISE EXCEPTION 'the acting user may not assign roles' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER user_role_a_grant_guard BEFORE INSERT ON identity.user_role
  FOR EACH ROW EXECUTE FUNCTION app.user_role_insert_guard();

CREATE FUNCTION app.user_role_update_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
  role_name text;
BEGIN
  IF NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.role_id IS DISTINCT FROM OLD.role_id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.scope_unit_id IS DISTINCT FROM OLD.scope_unit_id
     OR NEW.granted_by IS DISTINCT FROM OLD.granted_by
     OR NEW.granted_at IS DISTINCT FROM OLD.granted_at
     OR NEW.bootstrap IS DISTINCT FROM OLD.bootstrap THEN
    RAISE EXCEPTION 'a role grant cannot be rewritten; revoke it and grant again'
      USING ERRCODE = 'insufficient_privilege';
  END IF;

  -- Confirmation: once, by a different tenant_admin, only for roles that need it.
  IF NEW.confirmed_by IS DISTINCT FROM OLD.confirmed_by THEN
    IF OLD.confirmed_by IS NOT NULL THEN
      RAISE EXCEPTION 'grant already confirmed' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT name INTO role_name FROM identity.role WHERE id = OLD.role_id;
    IF NOT app.role_needs_confirmation(role_name) THEN
      RAISE EXCEPTION 'role % does not need confirmation', role_name
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF actor IS NULL OR NEW.confirmed_by IS DISTINCT FROM actor THEN
      RAISE EXCEPTION 'confirmed_by must be the acting user'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF actor = OLD.granted_by OR actor = OLD.user_id THEN
      RAISE EXCEPTION 'a second tenant_admin, not the grantor or grantee, must confirm'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT app.user_has_role(actor, 'tenant_admin') THEN
      RAISE EXCEPTION 'only a tenant_admin can confirm' USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.confirmed_at := now();
  ELSIF NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at THEN
    RAISE EXCEPTION 'confirmed_at is set by the database' USING ERRCODE = 'insufficient_privilege';
  END IF;

  -- Revocation: expiry may only move earlier, by someone who may assign roles.
  IF NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
    IF NEW.expires_at IS NULL OR (OLD.expires_at IS NOT NULL AND NEW.expires_at > OLD.expires_at)
    THEN
      RAISE EXCEPTION 'a role cannot be extended; grant it again'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF current_user <> 'app_owner'
       AND (actor IS NULL OR NOT app.user_has_permission(actor, 'roles.assign')) THEN
      RAISE EXCEPTION 'the acting user may not revoke roles'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER user_role_a_change_guard BEFORE UPDATE ON identity.user_role
  FOR EACH ROW EXECUTE FUNCTION app.user_role_update_guard();

-- Every grant, confirmation and revocation is audited in the same transaction.
CREATE FUNCTION app.require_role_change_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = 'role_change' AND e.target_type = 'user_role'
      AND e.target_id = NEW.user_id::text || ':' || NEW.role_id::text
      AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'role change for % has no role_change audit_event in this transaction',
      NEW.user_id USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER user_role_requires_audit AFTER INSERT OR UPDATE ON identity.user_role
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION app.require_role_change_audit();

REVOKE ALL ON FUNCTION app.acting_user(), app.role_needs_confirmation(text),
  app.user_has_role(uuid, text), app.user_has_permission(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.acting_user(), app.role_needs_confirmation(text),
  app.user_has_role(uuid, text), app.user_has_permission(uuid, text) TO app_rw;
"""


def _script(sql: str) -> None:
    """Multi-statement DDL on the migration's own connection (see 0001)."""
    driver_connection = op.get_bind().connection.driver_connection
    if driver_connection is None:
        raise RuntimeError("migration connection has no driver connection")
    await_only(driver_connection.execute(sql))


def upgrade() -> None:
    _script(UPGRADE)


def downgrade() -> None:
    raise NotImplementedError("0003 tightens security controls; rebuild instead of downgrading")
