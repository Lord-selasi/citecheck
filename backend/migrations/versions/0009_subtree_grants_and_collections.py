"""M1.0i (owner, 2026-12-13): subtree audience grants; the collection tree.

Added audience units come in two kinds. Each needs documents.decide and an
`audience_change` audit_event to change, as in 0007 and 0008:
- `audience_added_unit_ids` (0008): this unit only, which is the default;
- `audience_added_subtree_unit_ids` (new): this unit and every unit below it.
Adding HQ with its subtree amounts to a whole-tenant audience.

Collections are a folder hierarchy for organising and browsing, e.g. Law > Constitution.
They never affect access, which stays with the owning unit, audience and classification.
Each document sits in exactly one collection. Curators with documents.decide manage
collections, and every collection write and every move of a document between collections
needs a `collection_change` audit_event. Shared collections (tenant_id NULL) hold shared
documents and follow the shared-row rules: platform_admin only, audited. A tenant's
collection may sit under a shared one.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
-- ---------------------------------------------------------------------------------------
-- Subtree grants.
-- ---------------------------------------------------------------------------------------
ALTER TABLE content.document
  ADD COLUMN audience_added_subtree_unit_ids uuid[] NOT NULL DEFAULT '{}',
  DROP CONSTRAINT document_added_units_check,
  ADD CONSTRAINT document_added_units_check CHECK (
    (audience = 'unit_subtree'
     OR (cardinality(audience_added_unit_ids) = 0
         AND cardinality(audience_added_subtree_unit_ids) = 0))
    -- 64 = MAX_ADDED_UNITS in app/ingest/register.py, both lists together
    AND cardinality(audience_added_unit_ids) + cardinality(audience_added_subtree_unit_ids) <= 64
    AND array_position(audience_added_unit_ids, NULL) IS NULL
    AND array_position(audience_added_subtree_unit_ids, NULL) IS NULL
    AND NOT (audience_added_unit_ids && audience_added_subtree_unit_ids)
  );

DROP POLICY document_access ON content.document;
CREATE POLICY document_access ON content.document AS RESTRICTIVE FOR SELECT USING (
  (SELECT app.reader_sees_all())
  OR (classification <= (SELECT app.reader_clearance())
      AND (audience_unit_id IS NULL
           OR audience_unit_id = ANY ((SELECT app.reader_unit_path())::uuid[])
           OR (SELECT app.reader_unit()) = ANY (audience_added_unit_ids)
           OR audience_added_subtree_unit_ids && (SELECT app.reader_unit_path())::uuid[]))
);

-- ---------------------------------------------------------------------------------------
-- Collections.
-- ---------------------------------------------------------------------------------------
CREATE TABLE content.collection (
  id          uuid PRIMARY KEY,
  tenant_id   uuid REFERENCES content.tenant(id),   -- NULL = shared collection
  parent_id   uuid REFERENCES content.collection(id),
  -- '>' separates levels in a written path ("Law > Constitution").
  name        text NOT NULL CHECK (
                name = btrim(name) AND length(name) BETWEEN 1 AND 100
                AND name !~ '[>[:cntrl:]]'),
  name_key    text GENERATED ALWAYS AS (lower(name)) STORED,
  created_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT collection_sibling_name_unique UNIQUE NULLS NOT DISTINCT (tenant_id, parent_id, name_key),
  CONSTRAINT collection_not_own_parent CHECK (parent_id IS DISTINCT FROM id)
);
CREATE INDEX collection_parent_idx ON content.collection (parent_id);
CREATE INDEX collection_tenant_idx ON content.collection (tenant_id);

ALTER TABLE content.collection ENABLE ROW LEVEL SECURITY;
ALTER TABLE content.collection FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON content.collection FOR SELECT USING (app.tenant_visible(tenant_id));
CREATE POLICY tenant_insert ON content.collection FOR INSERT
  WITH CHECK (app.tenant_writable(tenant_id));
CREATE POLICY tenant_update ON content.collection FOR UPDATE
  USING (app.tenant_writable(tenant_id)) WITH CHECK (app.tenant_writable(tenant_id));
CREATE POLICY tenant_delete ON content.collection FOR DELETE
  USING (app.tenant_writable(tenant_id));

CREATE FUNCTION app.collection_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
  parent_tenant uuid;
  cursor_id uuid := NEW.parent_id;
  depth int := 1;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
    RAISE EXCEPTION 'a collection cannot change tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- Shared rows are guarded by the platform-admin rules (0002); tenant rows by permission.
  IF NEW.tenant_id IS NOT NULL AND current_user <> 'app_owner'
     AND (actor IS NULL OR NOT app.user_has_permission(actor, 'documents.decide')) THEN
    RAISE EXCEPTION 'managing collections needs documents.decide'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.parent_id IS NOT NULL THEN
    SELECT tenant_id INTO parent_tenant FROM content.collection WHERE id = NEW.parent_id;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'parent collection not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    -- A tenant collection may sit under its own tenant's or a shared one; a shared
    -- collection only under a shared one.
    IF parent_tenant IS NOT NULL AND parent_tenant IS DISTINCT FROM NEW.tenant_id THEN
      RAISE EXCEPTION 'parent collection belongs to another tenant'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  -- No cycles, at most 16 levels.
  WHILE cursor_id IS NOT NULL LOOP
    IF cursor_id = NEW.id THEN
      RAISE EXCEPTION 'a collection cannot be inside itself' USING ERRCODE = 'check_violation';
    END IF;
    depth := depth + 1;
    IF depth > 16 THEN
      RAISE EXCEPTION 'collections are at most 16 levels deep' USING ERRCODE = 'check_violation';
    END IF;
    SELECT parent_id INTO cursor_id FROM content.collection WHERE id = cursor_id;
  END LOOP;
  RETURN NEW;
END
$$;
CREATE TRIGGER collection_a_guard BEFORE INSERT OR UPDATE ON content.collection
  FOR EACH ROW EXECUTE FUNCTION app.collection_guard();

CREATE FUNCTION app.require_collection_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  target text := CASE WHEN TG_TABLE_NAME = 'collection' THEN 'collection' ELSE 'document' END;
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = 'collection_change' AND e.target_type = target
      AND e.target_id = NEW.id::text AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'change of % % has no collection_change audit_event', target, NEW.id
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER collection_requires_audit AFTER INSERT OR UPDATE
  ON content.collection DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  EXECUTE FUNCTION app.require_collection_audit();
CREATE CONSTRAINT TRIGGER collection_shared_write_audited AFTER INSERT OR UPDATE
  ON content.collection DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.tenant_id IS NULL) EXECUTE FUNCTION app.require_platform_audit();

-- Each document sits in exactly one collection. NOT VALID: rows from before collections
-- existed are left alone (and are filed by a curator); every new or changed row must have
-- one.
ALTER TABLE content.document
  ADD COLUMN collection_id uuid REFERENCES content.collection(id),
  ADD CONSTRAINT document_collection_required CHECK (collection_id IS NOT NULL) NOT VALID;
CREATE INDEX document_collection_idx ON content.document (collection_id);

CREATE OR REPLACE FUNCTION app.document_access_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
  added uuid;
  collection_tenant uuid;
BEGIN
  IF NEW.collection_id IS NOT NULL
     AND (TG_OP = 'INSERT' OR NEW.collection_id IS DISTINCT FROM OLD.collection_id) THEN
    SELECT tenant_id INTO collection_tenant FROM content.collection WHERE id = NEW.collection_id;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'collection not found' USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF collection_tenant IS NOT NULL AND collection_tenant IS DISTINCT FROM NEW.tenant_id THEN
      RAISE EXCEPTION 'collection belongs to another tenant'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'UPDATE' AND current_user <> 'app_owner'
       AND (actor IS NULL OR NOT app.user_has_permission(actor, 'documents.decide')) THEN
      RAISE EXCEPTION 'moving a document between collections needs documents.decide'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  IF TG_OP = 'UPDATE'
     AND NEW.audience IS NOT DISTINCT FROM OLD.audience
     AND NEW.audience_unit_id IS NOT DISTINCT FROM OLD.audience_unit_id
     AND NEW.audience_added_unit_ids IS NOT DISTINCT FROM OLD.audience_added_unit_ids
     AND NEW.audience_added_subtree_unit_ids
         IS NOT DISTINCT FROM OLD.audience_added_subtree_unit_ids
     AND NEW.classification IS NOT DISTINCT FROM OLD.classification THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND current_user <> 'app_owner'
     AND (actor IS NULL OR NOT app.user_has_permission(actor, 'documents.decide')) THEN
    RAISE EXCEPTION 'changing a document audience or classification needs documents.decide'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM app.check_audience_unit(NEW.audience_unit_id, NEW.tenant_id);
  FOREACH added IN ARRAY NEW.audience_added_unit_ids || NEW.audience_added_subtree_unit_ids
  LOOP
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
        OR OLD.audience_added_subtree_unit_ids IS DISTINCT FROM NEW.audience_added_subtree_unit_ids
        OR OLD.classification IS DISTINCT FROM NEW.classification)
  EXECUTE FUNCTION app.require_audience_audit();
CREATE CONSTRAINT TRIGGER document_collection_requires_audit AFTER UPDATE ON content.document
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (OLD.collection_id IS DISTINCT FROM NEW.collection_id)
  EXECUTE FUNCTION app.require_collection_audit();

-- A collection and everything below it, for search scope filters, per-collection offline
-- packs and per-collection eval results. Only collections the caller can see are walked.
CREATE FUNCTION app.collection_subtree(p_root uuid) RETURNS uuid[]
LANGUAGE sql STABLE AS $$
  WITH RECURSIVE down AS (
    SELECT c.id, 1 AS depth FROM content.collection c WHERE c.id = p_root
    UNION ALL
    SELECT c.id, down.depth + 1 FROM content.collection c JOIN down ON c.parent_id = down.id
    WHERE down.depth < 16
  )
  SELECT coalesce(array_agg(id), '{}'::uuid[]) FROM down
$$;

ALTER TABLE audit.audit_event DROP CONSTRAINT audit_event_action_check;
ALTER TABLE audit.audit_event ADD CONSTRAINT audit_event_action_check CHECK (action IN (
  'login', 'login_failed', 'invite_created', 'invite_redeemed',
  'device_registered', 'device_revoked', 'user_deactivated', 'view_source',
  'view_page_image', 'upload', 'approve', 'publish', 'retire', 'withdraw',
  'role_change', 'log_read_investigation', 'export_requested',
  'export_approved', 'export_rejected', 'config_change', 'pii_filter_failure',
  'validation_failure_burst', 'platform_admin_write', 'audience_change',
  'unit_transfer', 'clearance_change', 'collection_change'));

REVOKE ALL ON FUNCTION app.collection_subtree(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.collection_subtree(uuid) TO app_rw;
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
    raise NotImplementedError("0009 tightens security controls; rebuild instead of downgrading")
