"""M1.0b (owner, 2026-12-08): export requester and approver must be different users,
enforced in the database.

New append-only tables (activity.*: SELECT/INSERT only for app_rw):
- activity.export_request: who asked, why, what (scope).
- activity.export_approval: one decision per request (approve or reject).
Requester must be the acting user with export.request; approver must be the acting user
with export.approve and must not be the requester. Each request and decision needs its
audit_event (export_requested / export_approved / export_rejected) in the same
transaction.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
CREATE TABLE activity.export_request (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL REFERENCES content.tenant(id),
  requested_by    uuid NOT NULL REFERENCES identity.app_user(id),
  scope           jsonb NOT NULL,
  reason          text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 10 AND 2000),
  case_reference  text CHECK (case_reference IS NULL OR char_length(btrim(case_reference)) BETWEEN 3 AND 100),
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE activity.export_approval (
  id           uuid PRIMARY KEY,
  export_id    uuid NOT NULL UNIQUE REFERENCES activity.export_request(id),
  tenant_id    uuid NOT NULL REFERENCES content.tenant(id),
  approved_by  uuid NOT NULL REFERENCES identity.app_user(id),
  decision     text NOT NULL CHECK (decision IN ('approve', 'reject')),
  note         text,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER export_approval_inherit_tenant BEFORE INSERT ON activity.export_approval
  FOR EACH ROW EXECUTE FUNCTION app.inherit_tenant_id('activity.export_request', 'id:uuid', 'export_id');

-- Same four standard policies as every other table.
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['export_request', 'export_approval'] LOOP
    EXECUTE format('ALTER TABLE activity.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE activity.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_read ON activity.%I FOR SELECT USING (app.tenant_visible(tenant_id))', t);
    EXECUTE format('CREATE POLICY tenant_insert ON activity.%I FOR INSERT WITH CHECK (app.tenant_writable(tenant_id))', t);
    EXECUTE format('CREATE POLICY tenant_update ON activity.%I FOR UPDATE USING (app.tenant_writable(tenant_id)) WITH CHECK (app.tenant_writable(tenant_id))', t);
    EXECUTE format('CREATE POLICY tenant_delete ON activity.%I FOR DELETE USING (app.tenant_writable(tenant_id))', t);
  END LOOP;
END
$$;

CREATE FUNCTION app.export_request_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
BEGIN
  NEW.created_at := now();
  IF actor IS NULL OR NEW.requested_by IS DISTINCT FROM actor THEN
    RAISE EXCEPTION 'requested_by must be the acting user' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT app.user_has_permission(actor, 'export.request') THEN
    RAISE EXCEPTION 'the acting user may not request exports'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER export_request_a_guard BEFORE INSERT ON activity.export_request
  FOR EACH ROW EXECUTE FUNCTION app.export_request_guard();

CREATE FUNCTION app.export_approval_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  actor uuid := app.acting_user();
  requester uuid;
BEGIN
  NEW.created_at := now();
  IF actor IS NULL OR NEW.approved_by IS DISTINCT FROM actor THEN
    RAISE EXCEPTION 'approved_by must be the acting user' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT requested_by INTO requester FROM activity.export_request WHERE id = NEW.export_id;
  IF requester IS NULL THEN
    RAISE EXCEPTION 'export request not found' USING ERRCODE = 'foreign_key_violation';
  END IF;
  IF requester = actor THEN
    RAISE EXCEPTION 'the requester of an export cannot approve it'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT app.user_has_permission(actor, 'export.approve') THEN
    RAISE EXCEPTION 'the acting user may not approve exports'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER export_approval_a_guard BEFORE INSERT ON activity.export_approval
  FOR EACH ROW EXECUTE FUNCTION app.export_approval_guard();

ALTER TABLE audit.audit_event DROP CONSTRAINT audit_event_action_check;
ALTER TABLE audit.audit_event ADD CONSTRAINT audit_event_action_check CHECK (action IN (
  'login', 'login_failed', 'invite_created', 'invite_redeemed',
  'device_registered', 'device_revoked', 'user_deactivated', 'view_source',
  'view_page_image', 'upload', 'approve', 'publish', 'retire', 'withdraw',
  'role_change', 'log_read_investigation', 'export_requested',
  'export_approved', 'export_rejected', 'config_change', 'pii_filter_failure',
  'validation_failure_burst', 'platform_admin_write'));

CREATE FUNCTION app.require_export_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  expected_action text;
  target uuid;
BEGIN
  IF TG_TABLE_NAME = 'export_request' THEN
    expected_action := 'export_requested';
    target := NEW.id;
  ELSE
    expected_action := CASE NEW.decision WHEN 'approve' THEN 'export_approved' ELSE 'export_rejected' END;
    target := NEW.export_id;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = expected_action AND e.target_type = 'export'
      AND e.target_id = target::text AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'export % has no % audit_event in this transaction', target, expected_action
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER export_request_requires_audit AFTER INSERT ON activity.export_request
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION app.require_export_audit();
CREATE CONSTRAINT TRIGGER export_approval_requires_audit AFTER INSERT ON activity.export_approval
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION app.require_export_audit();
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
    raise NotImplementedError("0004 tightens security controls; rebuild instead of downgrading")
