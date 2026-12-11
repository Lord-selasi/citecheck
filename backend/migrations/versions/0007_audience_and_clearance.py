"""M1.0g (owner, 2026-12-11): document audience, user clearance and unit transfers.

Owner rules 3, 10 and 11:
- Read filter = tenant + published + classification <= user clearance
  + (audience = tenant OR the user's unit is inside the audience unit's subtree).
- Unit-only documents never leak: every table that carries document text or titles
  (document, document_version, page, section, chunk, chunk_enrichment, ocr_correction,
  ingestion_job, approval) hides rows the reader may not see, so refusals, "closest
  sections" and counts cannot reveal them.
- Changing a document's audience or classification needs documents.decide and an
  `audience_change` audit_event in the same transaction.
- A unit or clearance change takes effect on the next transaction (the filter reads the
  user row every time), bumps app_user.access_epoch (caches and offline packs key on it)
  and needs a `unit_transfer` / `clearance_change` audit_event in the same transaction.

Who is the reader:
- a user session (app.user_id set): that user's clearance and unit, only while active;
- a named system job (app.system_job set, no user): sees the whole tenant;
- anything else: public, tenant-wide documents only (fail closed).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
CREATE TYPE content.audience AS ENUM ('tenant', 'unit_subtree');

ALTER TABLE content.document
  ADD COLUMN audience content.audience NOT NULL DEFAULT 'tenant',
  ADD COLUMN audience_unit_id uuid REFERENCES identity.unit(id),
  ADD CONSTRAINT document_audience_unit_check
    CHECK ((audience = 'unit_subtree') = (audience_unit_id IS NOT NULL)),
  -- Units belong to a tenant, so shared national documents are always tenant-wide.
  ADD CONSTRAINT document_shared_audience_check
    CHECK (tenant_id IS NOT NULL OR audience = 'tenant');

ALTER TABLE identity.app_user
  ADD COLUMN clearance content.classification NOT NULL DEFAULT 'public',
  ADD COLUMN access_epoch int NOT NULL DEFAULT 0;

-- ---------------------------------------------------------------------------------------
-- Reader identity. Only app/core/db.py system_session() sets app.system_job.
-- ---------------------------------------------------------------------------------------
CREATE FUNCTION app.system_job() RETURNS text
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT nullif(current_setting('app.system_job', true), '')
$$;

CREATE FUNCTION app.reader_sees_all() RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT app.acting_user() IS NULL AND app.system_job() IS NOT NULL
$$;

-- NULL (sees nothing) for an unknown or inactive user.
CREATE FUNCTION app.reader_clearance() RETURNS content.classification
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN app.acting_user() IS NULL THEN 'public'::content.classification
    ELSE (SELECT u.clearance FROM identity.app_user u
          WHERE u.id = app.acting_user() AND u.status = 'active')
  END
$$;

-- The reader's unit and all its ancestors; empty without an active user or a unit.
CREATE FUNCTION app.reader_unit_path() RETURNS uuid[]
LANGUAGE sql STABLE AS $$
  WITH RECURSIVE up AS (
    SELECT un.id, un.parent_id, 1 AS depth
    FROM identity.app_user u JOIN identity.unit un ON un.id = u.unit_id
    WHERE u.id = app.acting_user() AND u.status = 'active'
    UNION ALL
    SELECT p.id, p.parent_id, up.depth + 1
    FROM identity.unit p JOIN up ON p.id = up.parent_id
    WHERE up.depth < 64
  )
  SELECT coalesce(array_agg(id), '{}'::uuid[]) FROM up
$$;

-- Scalar sub-selects make each helper run once per statement (InitPlan), not per row.
CREATE POLICY document_access ON content.document AS RESTRICTIVE FOR SELECT USING (
  (SELECT app.reader_sees_all())
  OR (classification <= (SELECT app.reader_clearance())
      AND (audience_unit_id IS NULL
           OR audience_unit_id = ANY ((SELECT app.reader_unit_path())::uuid[])))
);

-- Everything below a document follows the document: RLS on the parent applies inside
-- the EXISTS, so a hidden document hides its whole tree.
CREATE POLICY document_access ON content.document_version AS RESTRICTIVE FOR SELECT
  USING (EXISTS (SELECT 1 FROM content.document d WHERE d.id = document_id));
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['page', 'section', 'chunk', 'ingestion_job', 'approval'] LOOP
    EXECUTE format(
      'CREATE POLICY document_access ON content.%I AS RESTRICTIVE FOR SELECT '
      'USING (EXISTS (SELECT 1 FROM content.document_version v WHERE v.id = version_id))', t);
  END LOOP;
END
$$;
CREATE POLICY document_access ON content.chunk_enrichment AS RESTRICTIVE FOR SELECT
  USING (EXISTS (SELECT 1 FROM content.chunk c WHERE c.id = chunk_id));
CREATE POLICY document_access ON content.ocr_correction AS RESTRICTIVE FOR SELECT
  USING (EXISTS (SELECT 1 FROM content.page p WHERE p.id = page_id));

-- ---------------------------------------------------------------------------------------
-- Audience and classification changes: documents.decide, same-tenant unit, audited.
-- ---------------------------------------------------------------------------------------
CREATE FUNCTION app.check_audience_unit(p_unit uuid, p_tenant uuid) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  -- A shared document (no tenant) is rejected by document_shared_audience_check instead.
  IF p_unit IS NOT NULL AND p_tenant IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM identity.unit WHERE id = p_unit AND tenant_id = p_tenant
  ) THEN
    RAISE EXCEPTION 'unit is not in this tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
END
$$;

CREATE FUNCTION app.document_access_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
BEGIN
  IF TG_OP = 'INSERT' THEN
    PERFORM app.check_audience_unit(NEW.audience_unit_id, NEW.tenant_id);
    RETURN NEW;
  END IF;
  IF NEW.audience IS DISTINCT FROM OLD.audience
     OR NEW.audience_unit_id IS DISTINCT FROM OLD.audience_unit_id
     OR NEW.classification IS DISTINCT FROM OLD.classification THEN
    IF current_user <> 'app_owner'
       AND (actor IS NULL OR NOT app.user_has_permission(actor, 'documents.decide')) THEN
      RAISE EXCEPTION 'changing a document audience or classification needs documents.decide'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM app.check_audience_unit(NEW.audience_unit_id, NEW.tenant_id);
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER document_a_access_guard BEFORE INSERT OR UPDATE ON content.document
  FOR EACH ROW EXECUTE FUNCTION app.document_access_guard();

CREATE FUNCTION app.require_audience_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = 'audience_change' AND e.target_type = 'document'
      AND e.target_id = NEW.id::text AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'audience change of document % has no audience_change audit_event', NEW.id
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER document_audience_requires_audit AFTER UPDATE ON content.document
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (OLD.audience IS DISTINCT FROM NEW.audience
        OR OLD.audience_unit_id IS DISTINCT FROM NEW.audience_unit_id
        OR OLD.classification IS DISTINCT FROM NEW.classification)
  EXECUTE FUNCTION app.require_audience_audit();

-- ---------------------------------------------------------------------------------------
-- Unit transfers and clearance changes.
-- ---------------------------------------------------------------------------------------
CREATE FUNCTION app.app_user_access_guard() RETURNS trigger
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
    ELSIF NOT app.user_has_permission(actor, 'roles.assign') THEN
      RAISE EXCEPTION 'the acting user may not change units or clearance'
        USING ERRCODE = 'insufficient_privilege';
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
CREATE TRIGGER app_user_a_access_guard BEFORE INSERT OR UPDATE ON identity.app_user
  FOR EACH ROW EXECUTE FUNCTION app.app_user_access_guard();

CREATE FUNCTION app.require_user_access_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  needed text[] := '{}';
  a text;
BEGIN
  IF NEW.unit_id IS DISTINCT FROM OLD.unit_id THEN
    needed := array_append(needed, 'unit_transfer');
  END IF;
  IF NEW.clearance IS DISTINCT FROM OLD.clearance THEN
    needed := array_append(needed, 'clearance_change');
  END IF;
  FOREACH a IN ARRAY needed LOOP
    IF NOT EXISTS (
      SELECT 1 FROM audit.audit_event e
      WHERE e.action = a AND e.target_type = 'user'
        AND e.target_id = NEW.id::text AND app.written_in_this_xact(e.xmin)
    ) THEN
      RAISE EXCEPTION 'change of user % has no % audit_event', NEW.id, a
        USING ERRCODE = 'integrity_constraint_violation';
    END IF;
  END LOOP;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER app_user_access_requires_audit AFTER UPDATE ON identity.app_user
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (OLD.unit_id IS DISTINCT FROM NEW.unit_id OR OLD.clearance IS DISTINCT FROM NEW.clearance)
  EXECUTE FUNCTION app.require_user_access_audit();

ALTER TABLE audit.audit_event DROP CONSTRAINT audit_event_action_check;
ALTER TABLE audit.audit_event ADD CONSTRAINT audit_event_action_check CHECK (action IN (
  'login', 'login_failed', 'invite_created', 'invite_redeemed',
  'device_registered', 'device_revoked', 'user_deactivated', 'view_source',
  'view_page_image', 'upload', 'approve', 'publish', 'retire', 'withdraw',
  'role_change', 'log_read_investigation', 'export_requested',
  'export_approved', 'export_rejected', 'config_change', 'pii_filter_failure',
  'validation_failure_burst', 'platform_admin_write', 'audience_change',
  'unit_transfer', 'clearance_change'));

REVOKE ALL ON FUNCTION app.system_job(), app.reader_sees_all(), app.reader_clearance(),
  app.reader_unit_path(), app.check_audience_unit(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.system_job(), app.reader_sees_all(), app.reader_clearance(),
  app.reader_unit_path(), app.check_audience_unit(uuid, uuid) TO app_rw;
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
    raise NotImplementedError("0007 tightens security controls; rebuild instead of downgrading")
