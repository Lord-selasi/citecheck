"""Initial schema: every SPEC §5 table, enums, indexes, partitions, roles' grants, RLS, seed.

Revision ID: 0001
Revises:
Create Date: 2026-12-06

Owner decisions applied (docs/DECISIONS.md): A (all activity.* append-only), B (no tenant
context -> zero rows everywhere), C (tenant_id on every table, inherited from parent by
trigger), H (query_log PK (id, created_at) + composite FKs), J (status on
document_version).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.util import await_only

from app.core.ids import uuid7

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMAS = ("content", "identity", "activity", "audit")

# ---------------------------------------------------------------------------------------
# Helper functions: tenant context (SPEC §5.6, decision B) and tenant inheritance (C).
# ---------------------------------------------------------------------------------------
HELPERS = r"""
CREATE SCHEMA app;

-- NULL unless app.tenant_id is set to a non-empty value in this transaction.
-- missing_ok = true, so an unset setting gives NULL instead of an error (decision B).
CREATE FUNCTION app.current_tenant() RETURNS uuid
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT CASE
    WHEN current_setting('app.tenant_id', true) IS NOT NULL
     AND current_setting('app.tenant_id', true) <> ''
    THEN current_setting('app.tenant_id', true)::uuid
  END
$$;

-- The one standard policy predicate. On NOT NULL tables the IS NULL branch never matches;
-- on shared-document content it lets every tenant read shared rows, but only when a
-- tenant context is set.
CREATE FUNCTION app.tenant_visible(row_tenant uuid) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT app.current_tenant() IS NOT NULL
     AND (row_tenant IS NULL OR row_tenant = app.current_tenant())
$$;

-- Curator review screens and ingestion jobs need unpublished chunks; officers never do.
-- Set by the session helper from DB permissions, never from model output.
CREATE FUNCTION app.include_unpublished() RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT coalesce(current_setting('app.include_unpublished', true), '') = 'on'
$$;

-- BEFORE INSERT: copy tenant_id from the parent row; reject a supplied tenant_id that
-- differs. Args: parent table, parent key columns as "col:type,...", child FK columns
-- "col,...". Runs as the invoker, so the parent must be visible under RLS: a row from
-- another tenant is "not found".
CREATE FUNCTION app.inherit_tenant_id() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  parent_table text := TG_ARGV[0];
  parent_keys  text[] := string_to_array(TG_ARGV[1], ',');
  child_cols   text[] := string_to_array(TG_ARGV[2], ',');
  new_row      jsonb := to_jsonb(NEW);
  conditions   text := '';
  key_name     text;
  key_type     text;
  found_parent boolean;
  parent_tenant uuid;
BEGIN
  FOR i IN 1 .. array_length(parent_keys, 1) LOOP
    key_name := split_part(parent_keys[i], ':', 1);
    key_type := split_part(parent_keys[i], ':', 2);
    IF new_row ->> child_cols[i] IS NULL THEN
      RAISE EXCEPTION 'tenant inheritance: % has NULL %', TG_TABLE_NAME, child_cols[i]
        USING ERRCODE = 'foreign_key_violation';
    END IF;
    conditions := conditions || CASE WHEN i > 1 THEN ' AND ' ELSE '' END
      || format('%I = ($1 ->> %L)::%s', key_name, child_cols[i], key_type);
  END LOOP;

  EXECUTE format('SELECT true, tenant_id FROM %s WHERE %s', parent_table, conditions)
    INTO found_parent, parent_tenant
    USING new_row;

  IF found_parent IS NULL THEN
    RAISE EXCEPTION 'tenant inheritance: parent row in % not found for %',
      parent_table, TG_TABLE_NAME
      USING ERRCODE = 'foreign_key_violation';
  END IF;

  IF NEW.tenant_id IS NOT NULL AND NEW.tenant_id IS DISTINCT FROM parent_tenant THEN
    RAISE EXCEPTION 'tenant inheritance: % tenant_id does not match parent %',
      TG_TABLE_NAME, parent_table
      USING ERRCODE = 'check_violation';
  END IF;

  NEW.tenant_id := parent_tenant;
  RETURN NEW;
END
$$;
"""

ENUMS = r"""
CREATE SCHEMA content;
CREATE SCHEMA identity;
CREATE SCHEMA activity;
CREATE SCHEMA audit;
-- Monthly query_log partitions live apart so app_rw has no direct grant on them
-- (direct partition access would bypass the parent's RLS policies).
CREATE SCHEMA activity_part;

CREATE TYPE content.doc_type AS ENUM
  ('constitution', 'act', 'regulation', 'handbook', 'standing_order', 'circular', 'sop',
   'form_guide');
CREATE TYPE content.doc_status AS ENUM
  ('draft', 'in_review', 'approved', 'published', 'superseded', 'retired');
CREATE TYPE content.job_status AS ENUM
  ('queued', 'scanning', 'quarantined', 'extracting', 'needs_ocr_review', 'chunking',
   'embedding', 'ready_for_review', 'failed');
CREATE TYPE content.classification AS ENUM ('public', 'restricted', 'confidential');
CREATE TYPE activity.outcome AS ENUM
  ('answered', 'partial', 'refused', 'blocked', 'degraded', 'error');
CREATE TYPE activity.input_mode AS ENUM ('text', 'voice');
CREATE TYPE activity.feedback_rating AS ENUM ('helpful', 'wrong', 'incomplete', 'unclear');
CREATE TYPE identity.user_status AS ENUM ('invited', 'active', 'suspended', 'deactivated');
"""

# ---------------------------------------------------------------------------------------
# Tables (SPEC §5.2 to 5.5 as amended 2026-12-06).
# ---------------------------------------------------------------------------------------
TABLES = r"""
-- ===== content (tenant first: everything references it) =====
CREATE TABLE content.tenant (
  id          uuid PRIMARY KEY,
  code        text NOT NULL UNIQUE CHECK (code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  name        text NOT NULL,
  status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  settings    jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- ===== identity =====
CREATE TABLE identity.unit (
  id         uuid PRIMARY KEY,
  tenant_id  uuid NOT NULL REFERENCES content.tenant(id),
  parent_id  uuid REFERENCES identity.unit(id),
  name       text NOT NULL,
  level      text,
  region     text
);
CREATE INDEX unit_tenant_idx ON identity.unit (tenant_id);

CREATE TABLE identity.app_user (
  id                  uuid PRIMARY KEY,
  tenant_id           uuid NOT NULL REFERENCES content.tenant(id),
  idp_subject         text UNIQUE,          -- NULL until the Keycloak user exists
  service_number      text NOT NULL,
  display_name        text NOT NULL,
  rank                text,
  unit_id             uuid REFERENCES identity.unit(id),
  status              identity.user_status NOT NULL DEFAULT 'invited',
  phone_hmac          bytea,
  created_at          timestamptz NOT NULL DEFAULT now(),
  activated_at        timestamptz,
  deactivated_at      timestamptz,
  deactivated_reason  text,
  UNIQUE (tenant_id, service_number)
);

CREATE TABLE identity.role (
  id           uuid PRIMARY KEY,
  tenant_id    uuid NOT NULL REFERENCES content.tenant(id),
  name         text NOT NULL
               CHECK (name IN ('officer', 'supervisor', 'curator', 'auditor', 'tenant_admin')),
  permissions  text[] NOT NULL DEFAULT '{}',
  UNIQUE (tenant_id, name)
);

CREATE TABLE identity.user_role (
  user_id        uuid NOT NULL REFERENCES identity.app_user(id),
  role_id        uuid NOT NULL REFERENCES identity.role(id),
  tenant_id      uuid NOT NULL REFERENCES content.tenant(id),
  scope_unit_id  uuid REFERENCES identity.unit(id),
  granted_by     uuid REFERENCES identity.app_user(id),
  granted_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz,
  PRIMARY KEY (user_id, role_id)
);
CREATE INDEX user_role_tenant_idx ON identity.user_role (tenant_id);

CREATE TABLE identity.invitation (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL REFERENCES content.tenant(id),
  service_number  text NOT NULL,
  phone_hmac      bytea NOT NULL,
  token_hash      bytea NOT NULL UNIQUE,
  otp_hash        bytea NOT NULL,
  expires_at      timestamptz NOT NULL,
  used_at         timestamptz,
  attempts        int NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  issued_by       uuid REFERENCES identity.app_user(id),
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX invitation_tenant_service_idx ON identity.invitation (tenant_id, service_number);

CREATE TABLE identity.device (
  id             uuid PRIMARY KEY,
  user_id        uuid NOT NULL REFERENCES identity.app_user(id),
  tenant_id      uuid NOT NULL REFERENCES content.tenant(id),
  label          text,
  platform       text,
  credential_id  text UNIQUE,
  first_seen     timestamptz NOT NULL DEFAULT now(),
  last_seen      timestamptz,
  revoked_at     timestamptz,
  revoked_by     uuid REFERENCES identity.app_user(id)
);
CREATE INDEX device_user_idx ON identity.device (tenant_id, user_id);

-- ===== content =====
CREATE TABLE content.document (
  id              uuid PRIMARY KEY,
  tenant_id       uuid REFERENCES content.tenant(id),   -- NULL = shared national document
  title           text NOT NULL,
  short_title     text NOT NULL,
  doc_type        content.doc_type NOT NULL,
  issuing_body    text NOT NULL,
  classification  content.classification NOT NULL DEFAULT 'public',
  status          content.doc_status NOT NULL DEFAULT 'draft',  -- derived from versions (J)
  edition_label   text NOT NULL,
  edition_date    date NOT NULL,
  created_by      uuid REFERENCES identity.app_user(id),
  approved_by     uuid REFERENCES identity.app_user(id),
  created_at      timestamptz NOT NULL DEFAULT now(),
  -- NULLS NOT DISTINCT: two shared documents may not share a short_title either.
  UNIQUE NULLS NOT DISTINCT (tenant_id, short_title)
);

CREATE TABLE content.document_version (
  id                   uuid PRIMARY KEY,
  document_id          uuid NOT NULL REFERENCES content.document(id),
  tenant_id            uuid REFERENCES content.tenant(id),
  status               content.doc_status NOT NULL DEFAULT 'draft',
  version_label        text NOT NULL,
  effective_from       date,
  effective_to         date,
  source_s3_key        text,
  sha256               text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  page_count           int CHECK (page_count >= 0),
  ocr_used             boolean NOT NULL DEFAULT false,
  ocr_mean_confidence  real CHECK (ocr_mean_confidence BETWEEN 0 AND 1),
  published_at         timestamptz,
  superseded_by        uuid REFERENCES content.document_version(id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_id, sha256)
);
CREATE INDEX document_version_tenant_status_idx ON content.document_version (tenant_id, status);

CREATE TABLE content.page (
  id              uuid PRIMARY KEY,
  version_id      uuid NOT NULL REFERENCES content.document_version(id),
  tenant_id       uuid REFERENCES content.tenant(id),
  page_no         int NOT NULL CHECK (page_no >= 1),
  image_s3_key    text,
  has_text_layer  boolean NOT NULL DEFAULT false,
  ocr_engine      text,
  ocr_confidence  real CHECK (ocr_confidence BETWEEN 0 AND 1),
  reviewed_by     uuid REFERENCES identity.app_user(id),
  reviewed_at     timestamptz,
  UNIQUE (version_id, page_no)
);

CREATE TABLE content.section (
  id          uuid PRIMARY KEY,
  version_id  uuid NOT NULL REFERENCES content.document_version(id),
  tenant_id   uuid REFERENCES content.tenant(id),
  parent_id   uuid REFERENCES content.section(id),
  path        text NOT NULL,
  number      text,
  heading     text,
  ordinal     int NOT NULL,
  page_start  int,
  page_end    int,
  UNIQUE (version_id, path)
);

CREATE TABLE content.chunk (
  id               uuid PRIMARY KEY,
  version_id       uuid NOT NULL REFERENCES content.document_version(id),
  section_id       uuid REFERENCES content.section(id),
  tenant_id        uuid REFERENCES content.tenant(id),
  classification   content.classification NOT NULL DEFAULT 'public',
  status           content.doc_status NOT NULL DEFAULT 'draft',  -- copied from version (J)
  text             text NOT NULL,
  heading_path     text NOT NULL,
  token_count      int NOT NULL CHECK (token_count >= 0),
  page_start       int NOT NULL,
  page_end         int NOT NULL,
  char_start       int NOT NULL,
  char_end         int NOT NULL,
  embedding        vector(1024),
  sparse           jsonb,
  embedding_model  text,
  tsv              tsvector GENERATED ALWAYS AS
                     (to_tsvector('english'::regconfig, heading_path || ' ' || text)) STORED,
  CHECK (page_end >= page_start),
  CHECK (char_end >= char_start)
);
CREATE INDEX chunk_embedding_hnsw ON content.chunk USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunk_tsv_gin ON content.chunk USING gin (tsv);
CREATE INDEX chunk_tenant_status_idx ON content.chunk (tenant_id, status);
CREATE INDEX chunk_version_idx ON content.chunk (version_id);

CREATE TABLE content.chunk_enrichment (
  chunk_id       uuid PRIMARY KEY REFERENCES content.chunk(id),
  tenant_id      uuid REFERENCES content.tenant(id),
  keywords       text[] NOT NULL DEFAULT '{}',
  defined_terms  text[] NOT NULL DEFAULT '{}',
  cross_refs     uuid[] NOT NULL DEFAULT '{}'
);

CREATE TABLE content.ocr_correction (
  id              uuid PRIMARY KEY,
  page_id         uuid NOT NULL REFERENCES content.page(id),
  tenant_id       uuid REFERENCES content.tenant(id),
  original_text   text NOT NULL,
  corrected_text  text NOT NULL,
  corrected_by    uuid NOT NULL REFERENCES identity.app_user(id),
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ocr_correction_page_idx ON content.ocr_correction (page_id);

CREATE TABLE content.ingestion_job (
  id           uuid PRIMARY KEY,
  version_id   uuid NOT NULL REFERENCES content.document_version(id),
  tenant_id    uuid REFERENCES content.tenant(id),
  status       content.job_status NOT NULL DEFAULT 'queued',
  step_log     jsonb NOT NULL DEFAULT '[]'::jsonb,
  error        text,
  started_at   timestamptz,
  finished_at  timestamptz
);
CREATE INDEX ingestion_job_version_idx ON content.ingestion_job (version_id);

CREATE TABLE content.approval (
  id          uuid PRIMARY KEY,
  version_id  uuid NOT NULL REFERENCES content.document_version(id),
  tenant_id   uuid REFERENCES content.tenant(id),
  stage       text NOT NULL,
  decided_by  uuid NOT NULL REFERENCES identity.app_user(id),
  decision    text NOT NULL
              CHECK (decision IN ('approve', 'reject', 'publish', 'retire', 'withdraw')),
  note        text,
  decided_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX approval_version_idx ON content.approval (version_id);

CREATE TABLE content.corpus_version (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL REFERENCES content.tenant(id),
  number        int NOT NULL CHECK (number >= 0),
  published_at  timestamptz NOT NULL DEFAULT now(),
  reason        text NOT NULL,
  UNIQUE (tenant_id, number)
);

CREATE TABLE content.abbreviation (
  id          uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL REFERENCES content.tenant(id),
  short_form  text NOT NULL,
  expansion   text NOT NULL,
  created_by  uuid REFERENCES identity.app_user(id),  -- NULL for migration seeds
  UNIQUE (tenant_id, short_form)
);

CREATE TABLE content.stt_vocabulary (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL REFERENCES content.tenant(id),
  term          text NOT NULL,
  spoken_forms  text[] NOT NULL DEFAULT '{}',
  category      text NOT NULL CHECK (category IN ('rank', 'place', 'act', 'acronym', 'name')),
  UNIQUE (tenant_id, term)
);

-- ===== activity (append-only for app_rw: decision A, CLAUDE.md rule 8) =====
CREATE TABLE activity.conversation (
  id          uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL REFERENCES content.tenant(id),
  user_id     uuid NOT NULL REFERENCES identity.app_user(id),
  device_id   uuid REFERENCES identity.device(id),
  started_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversation_user_idx ON activity.conversation (tenant_id, user_id, started_at DESC);

CREATE TABLE activity.query_log (
  id                     uuid NOT NULL,
  tenant_id              uuid NOT NULL REFERENCES content.tenant(id),
  user_id                uuid NOT NULL REFERENCES identity.app_user(id),
  unit_id                uuid REFERENCES identity.unit(id),
  conversation_id        uuid REFERENCES activity.conversation(id),
  device_id              uuid REFERENCES identity.device(id),
  created_at             timestamptz NOT NULL,
  input_mode             activity.input_mode NOT NULL,
  stt_confidence         real CHECK (stt_confidence BETWEEN 0 AND 1),
  question_masked        text,
  question_original_enc  bytea,
  rewritten_query        text,
  pii_entities           jsonb,
  retrieved_chunk_ids    uuid[],
  rerank_scores          real[],
  gate_score             real,
  answer_json            jsonb,
  outcome                activity.outcome NOT NULL,
  dropped_sentences      int NOT NULL DEFAULT 0 CHECK (dropped_sentences >= 0),
  limited_verification   boolean NOT NULL DEFAULT false,
  cache_hit              boolean NOT NULL DEFAULT false,
  corpus_version         int,
  model_versions         jsonb,
  prompt_version         text,
  latency_ms             jsonb,
  client_ip_hmac         bytea,
  PRIMARY KEY (id, created_at)       -- decision H: partition key must be in the PK
) PARTITION BY RANGE (created_at);
CREATE INDEX query_log_user_idx ON activity.query_log (tenant_id, user_id, created_at DESC);
CREATE INDEX query_log_tenant_time_idx ON activity.query_log (tenant_id, created_at);

CREATE TABLE activity.answer_citation (
  id                uuid PRIMARY KEY,
  query_id          uuid NOT NULL,
  query_created_at  timestamptz NOT NULL,
  tenant_id         uuid NOT NULL REFERENCES content.tenant(id),
  sentence_index    int NOT NULL CHECK (sentence_index >= 0),
  chunk_id          uuid NOT NULL REFERENCES content.chunk(id),
  version_id        uuid NOT NULL REFERENCES content.document_version(id),
  quote             text NOT NULL,
  quote_match       boolean NOT NULL,
  entailment_score  real,
  verified          boolean NOT NULL,
  FOREIGN KEY (query_id, query_created_at) REFERENCES activity.query_log (id, created_at)
);
CREATE INDEX answer_citation_query_idx ON activity.answer_citation (query_id, query_created_at);

CREATE TABLE activity.feedback (
  id                uuid PRIMARY KEY,
  query_id          uuid NOT NULL,
  query_created_at  timestamptz NOT NULL,
  tenant_id         uuid NOT NULL REFERENCES content.tenant(id),
  user_id           uuid NOT NULL REFERENCES identity.app_user(id),
  rating            activity.feedback_rating NOT NULL,
  comment           text CHECK (char_length(comment) <= 500),
  created_at        timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (query_id, query_created_at) REFERENCES activity.query_log (id, created_at)
);
CREATE INDEX feedback_query_idx ON activity.feedback (query_id, query_created_at);

-- Append-only (decision A): current status = latest row per feedback_id.
CREATE TABLE activity.feedback_review (
  id           uuid PRIMARY KEY,
  feedback_id  uuid NOT NULL REFERENCES activity.feedback(id),
  tenant_id    uuid NOT NULL REFERENCES content.tenant(id),
  status       text NOT NULL,
  reviewed_by  uuid NOT NULL REFERENCES identity.app_user(id),
  error_code   text CHECK (error_code ~ '^E[1-7]$'),
  resolution   text,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX feedback_review_latest_idx ON activity.feedback_review (feedback_id, created_at DESC);

CREATE TABLE activity.offline_event (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL REFERENCES content.tenant(id),
  user_id         uuid NOT NULL REFERENCES identity.app_user(id),
  device_id       uuid REFERENCES identity.device(id),
  occurred_at     timestamptz NOT NULL,
  uploaded_at     timestamptz NOT NULL DEFAULT now(),
  kind            text NOT NULL CHECK (kind IN ('search', 'open_section')),
  payload_masked  jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX offline_event_user_idx ON activity.offline_event (tenant_id, user_id, occurred_at);

-- Append-only: written once when the run finishes.
CREATE TABLE activity.eval_run (
  id              uuid PRIMARY KEY,
  tenant_id       uuid NOT NULL REFERENCES content.tenant(id),
  started_at      timestamptz NOT NULL,
  finished_at     timestamptz NOT NULL,
  trigger         text NOT NULL CHECK (trigger IN ('manual', 'release', 'document_change')),
  corpus_version  int,
  model_versions  jsonb,
  prompt_version  text,
  settings        jsonb,
  passed          boolean NOT NULL,
  report_s3_key   text
);

CREATE TABLE activity.eval_result (
  run_id       uuid NOT NULL REFERENCES activity.eval_run(id),
  tenant_id    uuid NOT NULL REFERENCES content.tenant(id),
  set_name     text NOT NULL,
  question_id  text NOT NULL,
  metric       text NOT NULL,
  value        real,
  detail       jsonb,
  PRIMARY KEY (run_id, set_name, question_id, metric)
);

-- ===== audit =====
CREATE TABLE audit.audit_event (
  id           uuid PRIMARY KEY,
  tenant_id    uuid NOT NULL REFERENCES content.tenant(id),
  seq          bigint NOT NULL CHECK (seq >= 1),
  actor_id     uuid,
  actor_role   text,
  action       text NOT NULL CHECK (action IN (
                 'login', 'login_failed', 'invite_created', 'invite_redeemed',
                 'device_registered', 'device_revoked', 'user_deactivated', 'view_source',
                 'view_page_image', 'upload', 'approve', 'publish', 'retire', 'withdraw',
                 'role_change', 'log_read_investigation', 'export_requested',
                 'export_approved', 'config_change', 'pii_filter_failure',
                 'validation_failure_burst')),
  target_type  text,
  target_id    text,
  detail       jsonb NOT NULL DEFAULT '{}'::jsonb,
  ip_hmac      text CHECK (ip_hmac ~ '^[0-9a-f]{64}$'),
  created_at   timestamptz NOT NULL,
  prev_hash    text NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
  hash         text NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$'),
  UNIQUE (tenant_id, seq)
);

CREATE TABLE audit.audit_checkpoint (
  id          uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL REFERENCES content.tenant(id),
  last_seq    bigint NOT NULL,
  chain_hash  text NOT NULL CHECK (chain_hash ~ '^[0-9a-f]{64}$'),
  signature   bytea NOT NULL,
  s3_key      text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, last_seq)
);
"""

# Child tables and their parent (decision C). Format: (table, parent, "key:type,...",
# "child_fk,...").
INHERITANCE = [
    ("content.document_version", "content.document", "id:uuid", "document_id"),
    ("content.page", "content.document_version", "id:uuid", "version_id"),
    ("content.section", "content.document_version", "id:uuid", "version_id"),
    ("content.chunk", "content.document_version", "id:uuid", "version_id"),
    ("content.chunk_enrichment", "content.chunk", "id:uuid", "chunk_id"),
    ("content.ocr_correction", "content.page", "id:uuid", "page_id"),
    ("content.ingestion_job", "content.document_version", "id:uuid", "version_id"),
    ("content.approval", "content.document_version", "id:uuid", "version_id"),
    ("identity.user_role", "identity.app_user", "id:uuid", "user_id"),
    ("identity.device", "identity.app_user", "id:uuid", "user_id"),
    (
        "activity.answer_citation",
        "activity.query_log",
        "id:uuid,created_at:timestamptz",
        "query_id,query_created_at",
    ),
    (
        "activity.feedback",
        "activity.query_log",
        "id:uuid,created_at:timestamptz",
        "query_id,query_created_at",
    ),
    ("activity.feedback_review", "activity.feedback", "id:uuid", "feedback_id"),
    ("activity.eval_result", "activity.eval_run", "id:uuid", "run_id"),
]

# ---------------------------------------------------------------------------------------
# RLS (SPEC §5.6): enabled and FORCED on every table, one standard policy.
# ---------------------------------------------------------------------------------------
RLS = r"""
DO $$
DECLARE
  t record;
BEGIN
  FOR t IN
    SELECT n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('content', 'identity', 'activity', 'audit')
      AND c.relkind IN ('r', 'p')
      AND NOT (n.nspname = 'content' AND c.relname = 'tenant')
  LOOP
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', t.schema_name, t.table_name);
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', t.schema_name, t.table_name);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I.%I FOR ALL '
      'USING (app.tenant_visible(tenant_id)) WITH CHECK (app.tenant_visible(tenant_id))',
      t.schema_name, t.table_name);
  END LOOP;
END
$$;

-- Officers read published chunks only (SPEC §5.6 chunk_read). RESTRICTIVE, so it is ANDed
-- with tenant_isolation. Curator/ingestion sessions set app.include_unpublished.
CREATE POLICY chunk_read ON content.chunk AS RESTRICTIVE FOR SELECT
  USING (status = 'published' OR app.include_unpublished());

-- The tenant row itself: visible to its own tenant context, or by code to a named system
-- job that sets app.tenant_code to resolve its tenant id. No context -> no rows.
ALTER TABLE content.tenant ENABLE ROW LEVEL SECURITY;
ALTER TABLE content.tenant FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON content.tenant FOR ALL
  USING (
    id = app.current_tenant()
    OR (coalesce(current_setting('app.tenant_code', true), '') <> ''
        AND code = current_setting('app.tenant_code', true))
  )
  WITH CHECK (id = app.current_tenant());
"""

# ---------------------------------------------------------------------------------------
# query_log partitions (monthly) + default partition as a safety net so a missing month
# can never lose a log row (CLAUDE.md rule 9). Maintenance creates months ahead.
# ---------------------------------------------------------------------------------------
PARTITIONS = r"""
CREATE FUNCTION activity.ensure_query_log_partitions(months_ahead int DEFAULT 3)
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
      -- Defence in depth: partitions are not granted to app_rw, but carry RLS anyway.
      EXECUTE format('ALTER TABLE activity_part.%I ENABLE ROW LEVEL SECURITY', part_name);
      EXECUTE format('ALTER TABLE activity_part.%I FORCE ROW LEVEL SECURITY', part_name);
      EXECUTE format(
        'CREATE POLICY tenant_isolation ON activity_part.%I FOR ALL '
        'USING (app.tenant_visible(tenant_id)) WITH CHECK (app.tenant_visible(tenant_id))',
        part_name);
      created := created + 1;
    END IF;
  END LOOP;
  RETURN created;
END
$$;

CREATE TABLE activity_part.query_log_default PARTITION OF activity.query_log DEFAULT;
ALTER TABLE activity_part.query_log_default ENABLE ROW LEVEL SECURITY;
ALTER TABLE activity_part.query_log_default FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON activity_part.query_log_default FOR ALL
  USING (app.tenant_visible(tenant_id)) WITH CHECK (app.tenant_visible(tenant_id));

-- Rows in the default partition mean a month was missing when they were written; they
-- also block creating that month later. Maintenance alerts if this is ever non-zero.
CREATE FUNCTION activity.query_log_default_rows() RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$ SELECT count(*) FROM activity_part.query_log_default $$;

SELECT activity.ensure_query_log_partitions(12);
"""

# ---------------------------------------------------------------------------------------
# Grants (SPEC §5.6 as amended by decision A). No DELETE or TRUNCATE anywhere.
# ---------------------------------------------------------------------------------------
GRANTS = r"""
REVOKE ALL ON SCHEMA content, identity, activity, audit, app, activity_part FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app, activity FROM PUBLIC;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

GRANT USAGE ON SCHEMA content, identity, activity, audit, app TO app_rw;
-- activity_part: deliberately no USAGE for app_rw.

GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA content, identity, activity, audit TO app_rw;
GRANT UPDATE ON ALL TABLES IN SCHEMA content, identity TO app_rw;

ALTER DEFAULT PRIVILEGES IN SCHEMA content  GRANT SELECT, INSERT, UPDATE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA identity GRANT SELECT, INSERT, UPDATE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA activity GRANT SELECT, INSERT ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA audit    GRANT SELECT, INSERT ON TABLES TO app_rw;

GRANT EXECUTE ON FUNCTION app.current_tenant(), app.tenant_visible(uuid),
  app.include_unpublished() TO app_rw;
GRANT EXECUTE ON FUNCTION activity.ensure_query_log_partitions(int),
  activity.query_log_default_rows() TO app_rw;
"""

# ---------------------------------------------------------------------------------------
# Seed (SPEC §5.2/5.3; decisions E and F).
# ---------------------------------------------------------------------------------------
# Proposed permission list (decision F) — owner reviews before M0 sign-off.
ROLE_PERMISSIONS: dict[str, list[str]] = {
    "officer": [
        "ask",
        "sources.read",
        "history.read_own",
        "feedback.create",
        "devices.manage_own",
        "offline.use",
    ],
    "supervisor": [
        "stats.read_unit",
    ],
    "curator": [
        "documents.upload",
        "documents.review",
        "documents.correct_ocr",
        "documents.decide",  # approve/reject/publish/retire/withdraw; four-eyes in app
        "feedback.review",
        "eval.read",
    ],
    "auditor": [
        "audit.queries.search",
        "audit.queries.read_original",
        "audit.events.read",
        "export.request",
    ],
    "tenant_admin": [
        "users.invite",
        "users.read",
        "users.deactivate",
        "roles.assign",
        "devices.revoke",
        "hr_roster.upload",
        "export.approve",
        "config.change",
        "stats.read_all",
    ],
}

# Decision E. OCC expansion pending from the owner.
ABBREVIATIONS: dict[str, str] = {
    "CID": "Criminal Investigations Department",
    "IGP": "Inspector-General of Police",
    "DCOP": "Deputy Commissioner of Police",
    "MTTD": "Motor Traffic and Transport Department",
    "OCC": "TODO-owner",
}


def _script(sql: str) -> None:
    """Run a multi-statement DDL script on the migration's own connection/transaction.

    asyncpg prepares every statement it gets through SQLAlchemy, and a prepared statement
    may hold only one command; the raw driver connection uses the simple query protocol.
    """
    driver_connection = op.get_bind().connection.driver_connection
    if driver_connection is None:
        raise RuntimeError("migration connection has no driver connection")
    await_only(driver_connection.execute(sql))


def _check_pgvector() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
            RAISE EXCEPTION 'pgvector is not installed in this database; a superuser '
              'must run CREATE EXTENSION vector first (see infra/aws/README.md)';
          END IF;
        END $$;
        """
    )


def _seed() -> None:
    tenant_id = uuid7()
    # Seeds go through RLS like everything else: set the tenant context first.
    op.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)").bindparams(t=str(tenant_id)))
    op.execute(
        sa.text(
            "INSERT INTO content.tenant (id, code, name) "
            "VALUES (:id, 'GPS', 'Ghana Police Service')"
        ).bindparams(sa.bindparam("id", tenant_id, type_=sa.Uuid))
    )
    uuid_params = (sa.bindparam("id", type_=sa.Uuid), sa.bindparam("t", type_=sa.Uuid))
    for name, permissions in ROLE_PERMISSIONS.items():
        op.execute(
            sa.text(
                "INSERT INTO identity.role (id, tenant_id, name, permissions) "
                "VALUES (:id, :t, :name, :perms)"
            )
            .bindparams(*uuid_params, sa.bindparam("perms", type_=sa.ARRAY(sa.Text)))
            .bindparams(id=uuid7(), t=tenant_id, name=name, perms=permissions)
        )
    for short_form, expansion in ABBREVIATIONS.items():
        op.execute(
            sa.text(
                "INSERT INTO content.abbreviation (id, tenant_id, short_form, expansion) "
                "VALUES (:id, :t, :s, :e)"
            )
            .bindparams(*uuid_params)
            .bindparams(id=uuid7(), t=tenant_id, s=short_form, e=expansion)
        )
    op.execute(
        sa.text(
            "INSERT INTO content.corpus_version (id, tenant_id, number, reason) "
            "VALUES (:id, :t, 0, 'initial')"
        )
        .bindparams(*uuid_params)
        .bindparams(id=uuid7(), t=tenant_id)
    )
    op.execute("SELECT set_config('app.tenant_id', '', true)")


def upgrade() -> None:
    _check_pgvector()
    _script(HELPERS)
    _script(ENUMS)
    _script(TABLES)
    for table, parent, keys, child_cols in INHERITANCE:
        trigger = f"{table.split('.')[1]}_inherit_tenant"
        op.execute(
            f"CREATE TRIGGER {trigger} BEFORE INSERT ON {table} FOR EACH ROW "
            f"EXECUTE FUNCTION app.inherit_tenant_id('{parent}', '{keys}', '{child_cols}')"
        )
    _script(RLS)
    _script(PARTITIONS)
    _script(GRANTS)
    _seed()


def downgrade() -> None:
    op.execute(
        "DROP SCHEMA IF EXISTS activity_part, audit, activity, content, identity, app CASCADE"
    )
