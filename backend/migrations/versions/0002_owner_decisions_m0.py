"""Owner decisions on M0 items 3, 4 and 5 (2026-12-07).

3. Drafts visible only within the curator's own tenant. Chunk status changes only through
   a publish/approval decision taken by a user in the same transaction, and each such
   decision must have an audit_event. Chunks are born `draft`. Approvals are immutable.
4. Shared rows (tenant_id NULL) are read-only unless app.platform_admin = 'true', and
   every such write must be audited (`platform_admin_write`) in the same transaction.
5. Tenant lookup by code through a narrow SECURITY DEFINER function; the app.tenant_code
   policy branch is removed.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHARED_CAPABLE = (
    "content.document",
    "content.document_version",
    "content.page",
    "content.section",
    "content.chunk",
    "content.chunk_enrichment",
    "content.ocr_correction",
    "content.ingestion_job",
    "content.approval",
)

UPGRADE = r"""
-- ---------------------------------------------------------------------------------------
-- Helpers
-- ---------------------------------------------------------------------------------------
-- Set only by the platform-admin session helper (app/core/db.py); a test enforces that no
-- other application code mentions the setting.
CREATE FUNCTION app.platform_admin() RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT coalesce(current_setting('app.platform_admin', true), '') = 'true'
$$;

-- Writes: own tenant always; shared rows (tenant_id NULL) only for the platform admin.
CREATE FUNCTION app.tenant_writable(row_tenant uuid) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT app.current_tenant() IS NOT NULL
     AND ((row_tenant IS NOT NULL AND row_tenant = app.current_tenant())
          OR (row_tenant IS NULL AND app.platform_admin()))
$$;

-- True when a row was written by the current top-level transaction. Rows written inside
-- a savepoint carry a subtransaction id and fail this check, so callers fail closed.
CREATE FUNCTION app.written_in_this_xact(row_xmin xid) RETURNS boolean
LANGUAGE sql VOLATILE AS $$
  SELECT row_xmin = pg_current_xact_id()::xid
$$;

-- Decision 5: the one way to turn a tenant code into an id without a tenant context.
CREATE FUNCTION app.tenant_id_for_code(p_code text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
  SELECT id FROM content.tenant WHERE code = p_code AND status = 'active'
$$;

-- ---------------------------------------------------------------------------------------
-- Standard policies, version 2: read = tenant_visible, write = tenant_writable.
-- DELETE has a policy too, but app_rw has no DELETE grant; it exists for app_owner
-- maintenance such as retention.
-- ---------------------------------------------------------------------------------------
DO $$
DECLARE
  t record;
BEGIN
  FOR t IN
    SELECT n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('content', 'identity', 'activity', 'audit', 'activity_part')
      AND c.relkind IN ('r', 'p')
      AND NOT (n.nspname = 'content' AND c.relname = 'tenant')
  LOOP
    EXECUTE format('DROP POLICY tenant_isolation ON %I.%I', t.schema_name, t.table_name);
    EXECUTE format(
      'CREATE POLICY tenant_read ON %I.%I FOR SELECT USING (app.tenant_visible(tenant_id))',
      t.schema_name, t.table_name);
    EXECUTE format(
      'CREATE POLICY tenant_insert ON %I.%I FOR INSERT WITH CHECK (app.tenant_writable(tenant_id))',
      t.schema_name, t.table_name);
    EXECUTE format(
      'CREATE POLICY tenant_update ON %I.%I FOR UPDATE USING (app.tenant_writable(tenant_id)) '
      'WITH CHECK (app.tenant_writable(tenant_id))',
      t.schema_name, t.table_name);
    EXECUTE format(
      'CREATE POLICY tenant_delete ON %I.%I FOR DELETE USING (app.tenant_writable(tenant_id))',
      t.schema_name, t.table_name);
  END LOOP;
END
$$;

-- New monthly partitions get the same four policies.
CREATE OR REPLACE FUNCTION activity.ensure_query_log_partitions(months_ahead int DEFAULT 3)
RETURNS int
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  month_start date := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
  m date;
  part_name text;
  created int := 0;
BEGIN
  IF months_ahead < 0 OR months_ahead > 24 THEN
    RAISE EXCEPTION 'months_ahead must be between 0 and 24';
  END IF;
  FOR i IN 0 .. months_ahead LOOP
    m := (month_start + make_interval(months => i))::date;
    part_name := format('query_log_y%sm%s', to_char(m, 'YYYY'), to_char(m, 'MM'));
    IF to_regclass(format('activity_part.%I', part_name)) IS NULL THEN
      EXECUTE format(
        'CREATE TABLE activity_part.%I PARTITION OF activity.query_log '
        'FOR VALUES FROM (%L) TO (%L)',
        part_name,
        (m::timestamp AT TIME ZONE 'UTC'),
        ((m + interval '1 month')::timestamp AT TIME ZONE 'UTC'));
      EXECUTE format('ALTER TABLE activity_part.%I ENABLE ROW LEVEL SECURITY', part_name);
      EXECUTE format('ALTER TABLE activity_part.%I FORCE ROW LEVEL SECURITY', part_name);
      EXECUTE format('CREATE POLICY tenant_read ON activity_part.%I FOR SELECT '
                     'USING (app.tenant_visible(tenant_id))', part_name);
      EXECUTE format('CREATE POLICY tenant_insert ON activity_part.%I FOR INSERT '
                     'WITH CHECK (app.tenant_writable(tenant_id))', part_name);
      EXECUTE format('CREATE POLICY tenant_update ON activity_part.%I FOR UPDATE '
                     'USING (app.tenant_writable(tenant_id)) '
                     'WITH CHECK (app.tenant_writable(tenant_id))', part_name);
      EXECUTE format('CREATE POLICY tenant_delete ON activity_part.%I FOR DELETE '
                     'USING (app.tenant_writable(tenant_id))', part_name);
      created := created + 1;
    END IF;
  END LOOP;
  RETURN created;
END
$$;

-- ---------------------------------------------------------------------------------------
-- Decision 5: tenant row. Own tenant context only; the code-lookup branch is gone. The
-- app_owner branch exists solely so the SECURITY DEFINER lookup above (which runs as
-- app_owner, and FORCE applies to the owner too) can read it. app_rw never matches it.
-- ---------------------------------------------------------------------------------------
DROP POLICY tenant_self ON content.tenant;
CREATE POLICY tenant_self_read ON content.tenant FOR SELECT
  USING (id = app.current_tenant() OR current_user = 'app_owner');
CREATE POLICY tenant_self_insert ON content.tenant FOR INSERT
  WITH CHECK (id = app.current_tenant());
CREATE POLICY tenant_self_update ON content.tenant FOR UPDATE
  USING (id = app.current_tenant()) WITH CHECK (id = app.current_tenant());

-- ---------------------------------------------------------------------------------------
-- Decision 3: drafts only within the own tenant; shared drafts only for the platform admin.
-- ---------------------------------------------------------------------------------------
DROP POLICY chunk_read ON content.chunk;
CREATE POLICY chunk_read ON content.chunk AS RESTRICTIVE FOR SELECT USING (
  status = 'published'
  OR (app.include_unpublished() AND tenant_id IS NOT NULL AND tenant_id = app.current_tenant())
  OR (app.platform_admin() AND tenant_id IS NULL)
);

-- Chunks are born draft. Publication happens only through a decision (below).
CREATE FUNCTION app.chunk_insert_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status <> 'draft' THEN
    RAISE EXCEPTION 'chunks are created as draft; publish through an approval decision'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER chunk_insert_guard BEFORE INSERT ON content.chunk
  FOR EACH ROW EXECUTE FUNCTION app.chunk_insert_guard();

-- Any change of chunk.status needs app.decision_id = an approval written in this same
-- transaction by the acting user (so jobs, which have no user, can never do it), whose
-- decision matches the transition:
--   draft -> published        publish of this version
--   published -> superseded   publish of another version of the same document
--   published -> retired      retire or withdraw of this version
CREATE FUNCTION app.chunk_status_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  decision_id uuid := nullif(current_setting('app.decision_id', true), '')::uuid;
  acting_user text := nullif(current_setting('app.user_id', true), '');
  a record;
  same_document boolean;
BEGIN
  IF decision_id IS NULL THEN
    RAISE EXCEPTION 'chunk status changes only through a publish/approval decision'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT ap.decision, ap.version_id, ap.decided_by, ap.xmin AS row_xmin
    INTO a FROM content.approval ap WHERE ap.id = decision_id;
  IF NOT FOUND OR NOT app.written_in_this_xact(a.row_xmin) THEN
    RAISE EXCEPTION 'decision % is not an approval recorded in this transaction', decision_id
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF acting_user IS NULL OR a.decided_by::text <> acting_user THEN
    RAISE EXCEPTION 'decision must be taken by the acting user'
      USING ERRCODE = 'insufficient_privilege';
  END IF;

  IF OLD.status = 'draft' AND NEW.status = 'published'
     AND a.decision = 'publish' AND a.version_id = NEW.version_id THEN
    RETURN NEW;
  END IF;
  IF OLD.status = 'published' AND NEW.status = 'retired'
     AND a.decision IN ('retire', 'withdraw') AND a.version_id = OLD.version_id THEN
    RETURN NEW;
  END IF;
  IF OLD.status = 'published' AND NEW.status = 'superseded' AND a.decision = 'publish' THEN
    SELECT (old_v.document_id = new_v.document_id AND old_v.id <> new_v.id)
      INTO same_document
      FROM content.document_version old_v, content.document_version new_v
      WHERE old_v.id = OLD.version_id AND new_v.id = a.version_id;
    IF same_document THEN
      RETURN NEW;
    END IF;
  END IF;
  RAISE EXCEPTION 'chunk status % -> % is not allowed by decision %', OLD.status, NEW.status,
    a.decision USING ERRCODE = 'insufficient_privilege';
END
$$;
CREATE TRIGGER chunk_status_guard BEFORE UPDATE OF status ON content.chunk
  FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
  EXECUTE FUNCTION app.chunk_status_guard();

-- Approvals are a record of who decided what: never edited.
CREATE FUNCTION app.reject_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% rows cannot be changed', TG_TABLE_NAME
    USING ERRCODE = 'insufficient_privilege';
END
$$;
CREATE TRIGGER approval_immutable BEFORE UPDATE ON content.approval
  FOR EACH ROW EXECUTE FUNCTION app.reject_update();
-- Approvals are taken by people at the moment of insert.
CREATE FUNCTION app.approval_stamp() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.decided_at := now();
  RETURN NEW;
END
$$;
CREATE TRIGGER approval_stamp BEFORE INSERT ON content.approval
  FOR EACH ROW EXECUTE FUNCTION app.approval_stamp();

-- Every publish/retire/withdraw decision must be audited in the same transaction
-- (checked at commit).
CREATE FUNCTION app.require_decision_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.target_type = 'approval' AND e.target_id = NEW.id::text
      AND e.action = NEW.decision AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'approval % (%) has no audit_event in this transaction', NEW.id,
      NEW.decision USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER approval_requires_audit AFTER INSERT ON content.approval
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.decision IN ('publish', 'retire', 'withdraw'))
  EXECUTE FUNCTION app.require_decision_audit();

CREATE INDEX audit_event_target_idx ON audit.audit_event (tenant_id, target_type, target_id);

-- ---------------------------------------------------------------------------------------
-- Decision 4: every write to a shared row must be audited in the same transaction.
-- ---------------------------------------------------------------------------------------
ALTER TABLE audit.audit_event DROP CONSTRAINT audit_event_action_check;
ALTER TABLE audit.audit_event ADD CONSTRAINT audit_event_action_check CHECK (action IN (
  'login', 'login_failed', 'invite_created', 'invite_redeemed',
  'device_registered', 'device_revoked', 'user_deactivated', 'view_source',
  'view_page_image', 'upload', 'approve', 'publish', 'retire', 'withdraw',
  'role_change', 'log_read_investigation', 'export_requested',
  'export_approved', 'config_change', 'pii_filter_failure',
  'validation_failure_burst', 'platform_admin_write'));
CREATE INDEX audit_event_action_idx ON audit.audit_event (tenant_id, action);

CREATE FUNCTION app.require_platform_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = 'platform_admin_write' AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'write to shared row in % has no platform_admin_write audit_event',
      TG_TABLE_NAME USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION app.platform_admin(), app.tenant_writable(uuid),
  app.written_in_this_xact(xid), app.tenant_id_for_code(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.platform_admin(), app.tenant_writable(uuid),
  app.written_in_this_xact(xid), app.tenant_id_for_code(text) TO app_rw;
"""


def _script(sql: str) -> None:
    """Multi-statement DDL on the migration's own connection (see 0001)."""
    driver_connection = op.get_bind().connection.driver_connection
    if driver_connection is None:
        raise RuntimeError("migration connection has no driver connection")
    await_only(driver_connection.execute(sql))


def upgrade() -> None:
    _script(UPGRADE)
    for table in SHARED_CAPABLE:
        name = table.split(".")[1]
        _script(
            f"CREATE CONSTRAINT TRIGGER {name}_shared_write_audited "
            f"AFTER INSERT OR UPDATE ON {table} DEFERRABLE INITIALLY DEFERRED "
            f"FOR EACH ROW WHEN (NEW.tenant_id IS NULL) "
            f"EXECUTE FUNCTION app.require_platform_audit()"
        )


def downgrade() -> None:
    raise NotImplementedError(
        "0002 tightens security controls; restore from backup or rebuild instead of downgrading"
    )
