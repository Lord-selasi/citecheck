"""M1.0c (owner, 2026-12-08): every read of an original question needs a case reference
and a written reason, is audited as log_read_investigation, and appears in a monthly
report for tenant_admin.

- app_rw loses SELECT on activity.query_log.question_original_enc (column privilege);
  every other column stays readable.
- activity.read_question_original(...) (SECURITY DEFINER) is the only read path: it
  checks the acting user holds audit.queries.read_original, records the read in
  activity.investigation_read and returns the ciphertext. Decryption stays in the app.
- Each investigation_read row needs a log_read_investigation audit_event for that query
  in the same transaction (checked at commit).
- app_rw has no direct SELECT or INSERT on investigation_read; tenant_admins read it
  through activity.investigation_report(month).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
CREATE TABLE activity.investigation_read (
  id                uuid PRIMARY KEY,
  tenant_id         uuid NOT NULL REFERENCES content.tenant(id),
  auditor_id        uuid NOT NULL REFERENCES identity.app_user(id),
  query_id          uuid NOT NULL,
  query_created_at  timestamptz NOT NULL,
  case_reference    text NOT NULL CHECK (char_length(btrim(case_reference)) BETWEEN 3 AND 100),
  reason            text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 20 AND 2000),
  read_at           timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (query_id, query_created_at) REFERENCES activity.query_log (id, created_at)
);
CREATE INDEX investigation_read_month_idx ON activity.investigation_read (tenant_id, read_at);
CREATE TRIGGER investigation_read_inherit_tenant BEFORE INSERT ON activity.investigation_read
  FOR EACH ROW EXECUTE FUNCTION app.inherit_tenant_id(
    'activity.query_log', 'id:uuid,created_at:timestamptz', 'query_id,query_created_at');

ALTER TABLE activity.investigation_read ENABLE ROW LEVEL SECURITY;
ALTER TABLE activity.investigation_read FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON activity.investigation_read FOR SELECT
  USING (app.tenant_visible(tenant_id));
CREATE POLICY tenant_insert ON activity.investigation_read FOR INSERT
  WITH CHECK (app.tenant_writable(tenant_id));
CREATE POLICY tenant_update ON activity.investigation_read FOR UPDATE
  USING (app.tenant_writable(tenant_id)) WITH CHECK (app.tenant_writable(tenant_id));
CREATE POLICY tenant_delete ON activity.investigation_read FOR DELETE
  USING (app.tenant_writable(tenant_id));

-- Only the functions below touch this table.
REVOKE ALL ON activity.investigation_read FROM app_rw;

-- The encrypted original is not readable directly by the app role.
REVOKE SELECT ON activity.query_log FROM app_rw;
GRANT SELECT (id, tenant_id, user_id, unit_id, conversation_id, device_id, created_at,
  input_mode, stt_confidence, question_masked, rewritten_query, pii_entities,
  retrieved_chunk_ids, rerank_scores, gate_score, answer_json, outcome, dropped_sentences,
  limited_verification, cache_hit, corpus_version, model_versions, prompt_version,
  latency_ms, client_ip_hmac) ON activity.query_log TO app_rw;

CREATE FUNCTION activity.read_question_original(
  p_read_id uuid, p_query_id uuid, p_query_created_at timestamptz, p_case_reference text,
  p_reason text
) RETURNS bytea
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  actor uuid := app.acting_user();
  ciphertext bytea;
  found_row boolean;
BEGIN
  -- Runs as app_owner, but FORCE RLS still applies with the caller's tenant context.
  IF app.current_tenant() IS NULL OR actor IS NULL THEN
    RAISE EXCEPTION 'investigation reads need a tenant and an acting user'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT app.user_has_permission(actor, 'audit.queries.read_original') THEN
    RAISE EXCEPTION 'the acting user may not read original questions'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT true, q.question_original_enc INTO found_row, ciphertext
    FROM activity.query_log q
    WHERE q.id = p_query_id AND q.created_at = p_query_created_at;
  IF found_row IS NULL THEN
    RAISE EXCEPTION 'query not found' USING ERRCODE = 'no_data_found';
  END IF;
  -- CHECK constraints reject a missing or token case reference or reason.
  INSERT INTO activity.investigation_read
    (id, auditor_id, query_id, query_created_at, case_reference, reason)
  VALUES (p_read_id, actor, p_query_id, p_query_created_at,
          btrim(p_case_reference), btrim(p_reason));
  RETURN ciphertext;
END
$$;

CREATE FUNCTION app.require_investigation_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM audit.audit_event e
    WHERE e.action = 'log_read_investigation' AND e.target_type = 'query'
      AND e.target_id = NEW.query_id::text AND app.written_in_this_xact(e.xmin)
  ) THEN
    RAISE EXCEPTION 'investigation read of % has no log_read_investigation audit_event',
      NEW.query_id USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER investigation_read_requires_audit
  AFTER INSERT ON activity.investigation_read
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION app.require_investigation_audit();

-- Monthly report of reads, for tenant_admin only.
CREATE FUNCTION activity.investigation_report(p_month date)
RETURNS TABLE (
  read_at timestamptz, auditor_id uuid, auditor_name text, query_id uuid,
  case_reference text, reason text
)
LANGUAGE plpgsql STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  actor uuid := app.acting_user();
  month_start timestamptz := date_trunc('month', p_month::timestamp) AT TIME ZONE 'UTC';
BEGIN
  IF app.current_tenant() IS NULL OR actor IS NULL
     OR NOT app.user_has_role(actor, 'tenant_admin') THEN
    RAISE EXCEPTION 'only a tenant_admin can see the investigation report'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
    SELECT r.read_at, r.auditor_id, u.display_name, r.query_id, r.case_reference, r.reason
    FROM activity.investigation_read r
    JOIN identity.app_user u ON u.id = r.auditor_id
    WHERE r.read_at >= month_start AND r.read_at < month_start + interval '1 month'
    ORDER BY r.read_at;
END
$$;

REVOKE ALL ON FUNCTION activity.read_question_original(uuid, uuid, timestamptz, text, text),
  activity.investigation_report(date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION activity.read_question_original(uuid, uuid, timestamptz, text, text),
  activity.investigation_report(date) TO app_rw;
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
    raise NotImplementedError("0005 tightens security controls; rebuild instead of downgrading")
