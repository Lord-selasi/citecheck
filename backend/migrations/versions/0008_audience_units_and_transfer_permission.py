"""M1.0h (owner, 2026-12-13): explicitly added audience units; units.transfer permission.

- No automatic upward inheritance: a unit-only document is visible to its owning unit's
  subtree (document.audience_unit_id) only. Other units, HQ included, see it only when
  added explicitly to document.audience_added_unit_ids. An added unit grants that unit's
  own members, not its subtree: adding HQ (the root) must not open the document to the
  whole tenant. Adding or removing a unit is an audience change: documents.decide and an
  `audience_change` audit_event in the same transaction, as in 0007.
- Unit transfers need the new `units.transfer` permission instead of roles.assign (still
  never for oneself; the HR roster job may still transfer). Clearance changes stay with
  roles.assign: they grant access, like roles do.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
ALTER TABLE content.document
  ADD COLUMN audience_added_unit_ids uuid[] NOT NULL DEFAULT '{}',
  ADD CONSTRAINT document_added_units_check CHECK (
    (audience = 'unit_subtree' OR cardinality(audience_added_unit_ids) = 0)
    AND cardinality(audience_added_unit_ids) <= 64  -- MAX_ADDED_UNITS in app/ingest/register.py
    AND array_position(audience_added_unit_ids, NULL) IS NULL
  );

-- The reader's own unit (not its ancestors); NULL without an active user.
CREATE FUNCTION app.reader_unit() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT u.unit_id FROM identity.app_user u
  WHERE u.id = app.acting_user() AND u.status = 'active'
$$;

DROP POLICY document_access ON content.document;
CREATE POLICY document_access ON content.document AS RESTRICTIVE FOR SELECT USING (
  (SELECT app.reader_sees_all())
  OR (classification <= (SELECT app.reader_clearance())
      AND (audience_unit_id IS NULL
           OR audience_unit_id = ANY ((SELECT app.reader_unit_path())::uuid[])
           OR (SELECT app.reader_unit()) = ANY (audience_added_unit_ids)))
);

CREATE OR REPLACE FUNCTION app.document_access_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
  added uuid;
BEGIN
  IF TG_OP = 'UPDATE'
     AND NEW.audience IS NOT DISTINCT FROM OLD.audience
     AND NEW.audience_unit_id IS NOT DISTINCT FROM OLD.audience_unit_id
     AND NEW.audience_added_unit_ids IS NOT DISTINCT FROM OLD.audience_added_unit_ids
     AND NEW.classification IS NOT DISTINCT FROM OLD.classification THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND current_user <> 'app_owner'
     AND (actor IS NULL OR NOT app.user_has_permission(actor, 'documents.decide')) THEN
    RAISE EXCEPTION 'changing a document audience or classification needs documents.decide'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM app.check_audience_unit(NEW.audience_unit_id, NEW.tenant_id);
  FOREACH added IN ARRAY NEW.audience_added_unit_ids LOOP
    PERFORM app.check_audience_unit(added, NEW.tenant_id);
  END LOOP;
  RETURN NEW;
END
$$;

DROP TRIGGER document_audience_requires_audit ON content.document;
CREATE CONSTRAINT TRIGGER document_audience_requires_audit AFTER UPDATE ON content.document
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (OLD.audience IS DISTINCT FROM NEW.audience
        OR OLD.audience_unit_id IS DISTINCT FROM NEW.audience_unit_id
        OR OLD.audience_added_unit_ids IS DISTINCT FROM NEW.audience_added_unit_ids
        OR OLD.classification IS DISTINCT FROM NEW.classification)
  EXECUTE FUNCTION app.require_audience_audit();

CREATE OR REPLACE FUNCTION app.app_user_access_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
BEGIN
  IF TG_OP = 'INSERT' THEN
    -- New accounts start at the lowest clearance; raising it is an audited change.
    IF current_user <> 'app_owner'
       AND (NEW.clearance <> 'public' OR NEW.access_epoch <> 0) THEN
      RAISE EXCEPTION 'new users start with public clearance'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.access_epoch IS DISTINCT FROM OLD.access_epoch THEN
    RAISE EXCEPTION 'access_epoch is set by the database' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.unit_id IS NOT DISTINCT FROM OLD.unit_id
     AND NEW.clearance IS NOT DISTINCT FROM OLD.clearance THEN
    RETURN NEW;
  END IF;

  IF current_user <> 'app_owner' THEN
    IF actor IS NULL THEN
      -- The HR roster job may move people between units; it never changes clearance.
      IF app.system_job() IS DISTINCT FROM 'hr_roster_check'
         OR NEW.clearance IS DISTINCT FROM OLD.clearance THEN
        RAISE EXCEPTION 'unit and clearance changes need an admin or the HR roster job'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
    ELSIF actor = OLD.id THEN
      RAISE EXCEPTION 'nobody can change their own unit or clearance'
        USING ERRCODE = 'insufficient_privilege';
    ELSE
      IF NEW.unit_id IS DISTINCT FROM OLD.unit_id
         AND NOT app.user_has_permission(actor, 'units.transfer') THEN
        RAISE EXCEPTION 'the acting user may not transfer users between units'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
      IF NEW.clearance IS DISTINCT FROM OLD.clearance
         AND NOT app.user_has_permission(actor, 'roles.assign') THEN
        RAISE EXCEPTION 'the acting user may not change clearance'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
    END IF;
  END IF;
  IF NEW.unit_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM identity.unit WHERE id = NEW.unit_id AND tenant_id = NEW.tenant_id
  ) THEN
    RAISE EXCEPTION 'unit is not in this tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.access_epoch := OLD.access_epoch + 1;
  RETURN NEW;
END
$$;

-- Every existing tenant_admin role gains units.transfer. Roles are tenant rows, so each
-- tenant's context is set in turn (app_owner may read content.tenant, see 0002).
DO $$
DECLARE
  t uuid;
BEGIN
  FOR t IN SELECT id FROM content.tenant LOOP
    PERFORM set_config('app.tenant_id', t::text, true);
    UPDATE identity.role SET permissions = array_append(permissions, 'units.transfer')
    WHERE tenant_id = t AND name = 'tenant_admin'
      AND NOT ('units.transfer' = ANY (permissions));
  END LOOP;
  PERFORM set_config('app.tenant_id', '', true);
END
$$;

REVOKE ALL ON FUNCTION app.reader_unit() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.reader_unit() TO app_rw;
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
    raise NotImplementedError("0008 tightens security controls; rebuild instead of downgrading")
