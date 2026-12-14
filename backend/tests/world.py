"""Builds one row in every app table for a tenant, plus a shared document, so security
tests are never vacuous (a zero-row assertion on an empty table proves nothing)."""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import asyncpg

from app.core.ids import uuid7
from tests.conftest import set_tenant

FAKE_HASH = "0" * 64

# Every table in SPEC §5 (as amended 2026-12-06).
ALL_TABLES = (
    "content.tenant",
    "content.collection",
    "content.document",
    "content.document_version",
    "content.page",
    "content.section",
    "content.chunk",
    "content.chunk_enrichment",
    "content.ocr_correction",
    "content.ingestion_job",
    "content.approval",
    "content.corpus_version",
    "content.abbreviation",
    "content.stt_vocabulary",
    "identity.app_user",
    "identity.unit",
    "identity.role",
    "identity.user_role",
    "identity.invitation",
    "identity.device",
    "activity.conversation",
    "activity.query_log",
    "activity.answer_citation",
    "activity.feedback",
    "activity.feedback_review",
    "activity.offline_event",
    "activity.eval_run",
    "activity.eval_result",
    "activity.export_request",
    "activity.export_approval",
    "activity.investigation_read",
    "audit.audit_event",
    "audit.audit_checkpoint",
)

# Tables app_rw cannot SELECT at all: reached only through SECURITY DEFINER functions.
NO_APP_SELECT = ("activity.investigation_read",)

# Placeholder ciphertext for the original question (real encryption arrives in M2).
FAKE_CIPHERTEXT = b"\x01\x04key1" + b"\x00" * 12 + b"ciphertext"

# Tables whose rows can be shared (tenant_id NULL) under a shared national document.
SHARED_CAPABLE = (
    "content.collection",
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


@dataclass(frozen=True)
class World:
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    admin_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    chunk_id: uuid.UUID
    shared_document_id: uuid.UUID
    shared_version_id: uuid.UUID
    shared_chunk_id: uuid.UUID
    draft_chunk_id: uuid.UUID
    shared_draft_chunk_id: uuid.UUID
    query_id: uuid.UUID
    query_created_at: datetime
    feedback_id: uuid.UUID


class AuditSeq:
    """Raw test audit rows need a gap-free seq per tenant."""

    def __init__(self) -> None:
        self.value = 0

    def next(self) -> int:
        self.value += 1
        return self.value


async def audit_row(
    conn: asyncpg.Connection,
    tenant_id: uuid.UUID,
    seq: AuditSeq,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
) -> None:
    # Hash values are placeholders; chain validity is tested separately (test_audit_chain*).
    await conn.execute(
        """INSERT INTO audit.audit_event (id, tenant_id, seq, action, target_type, target_id,
             created_at, prev_hash, hash) VALUES ($1, $2, $3, $4, $5, $6, now(), $7, $7)""",
        uuid7(),
        tenant_id,
        seq.next(),
        action,
        target_type,
        target_id,
        FAKE_HASH,
    )


async def publish_version(
    conn: asyncpg.Connection,
    tenant_id: uuid.UUID,
    seq: AuditSeq,
    version_id: uuid.UUID,
    user_id: uuid.UUID,
    chunk_ids: list[uuid.UUID],
) -> uuid.UUID:
    """The decision path (owner decision 3): approval + audit + bound decision + update.

    Caller is inside a transaction with app.tenant_id, app.user_id = user_id and
    app.include_unpublished = 'on' (plus app.platform_admin for shared documents)."""
    approval_id = uuid7()
    await conn.execute(
        """INSERT INTO content.approval (id, version_id, stage, decided_by, decision)
           VALUES ($1, $2, 'publish', $3, 'publish')""",
        approval_id,
        version_id,
        user_id,
    )
    await audit_row(conn, tenant_id, seq, "publish", "approval", str(approval_id))
    await conn.execute("SELECT set_config('app.decision_id', $1, true)", str(approval_id))
    await conn.execute(
        "UPDATE content.chunk SET status = 'published' WHERE id = ANY($1::uuid[])", chunk_ids
    )
    await conn.execute("SELECT set_config('app.decision_id', '', true)")
    return approval_id


async def document_tree(
    conn: asyncpg.Connection,
    tenant_id: uuid.UUID | None,
    audit_tenant: uuid.UUID,
    seq: AuditSeq,
    user_id: uuid.UUID,
    short_title: str,
    uploader_id: uuid.UUID,
    *,
    audience_unit_id: uuid.UUID | None = None,
    classification: str = "public",
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Collection, document, version, page, section, one published and one draft chunk."""
    doc_id, version_id, page_id, section_id = (uuid7() for _ in range(4))
    chunk_id, draft_chunk_id, collection_id = uuid7(), uuid7(), uuid7()
    await conn.execute(
        "INSERT INTO content.collection (id, tenant_id, name) VALUES ($1, $2, $3)",
        collection_id,
        tenant_id,
        f"Collection {short_title}",
    )
    await audit_row(conn, audit_tenant, seq, "collection_change", "collection", str(collection_id))
    await conn.execute(
        """INSERT INTO content.document (id, tenant_id, title, short_title, doc_type,
             issuing_body, edition_label, edition_date, created_by, audience,
             audience_unit_id, classification, collection_id)
           VALUES ($1, $2, $3, $3, 'handbook', 'Test body', '1st', '2020-01-01', $4,
             CASE WHEN $5::uuid IS NULL THEN 'tenant' ELSE 'unit_subtree' END::content.audience,
             $5, $6::content.classification, $7)""",
        doc_id,
        tenant_id,
        short_title,
        user_id,
        audience_unit_id,
        classification,
        collection_id,
    )
    # Children omit tenant_id: the trigger copies it from the parent (decision C).
    await conn.execute(
        """INSERT INTO content.document_version (id, document_id, version_label, sha256,
             uploaded_by) VALUES ($1, $2, 'v1', $3, $4)""",
        version_id,
        doc_id,
        hashlib.sha256(version_id.bytes).hexdigest(),
        uploader_id,
    )
    await conn.execute(
        "INSERT INTO content.page (id, version_id, page_no) VALUES ($1, $2, 1)",
        page_id,
        version_id,
    )
    await conn.execute(
        """INSERT INTO content.section (id, version_id, path, ordinal)
           VALUES ($1, $2, 's.1', 1)""",
        section_id,
        version_id,
    )
    for cid in (chunk_id, draft_chunk_id):
        await conn.execute(
            """INSERT INTO content.chunk (id, version_id, section_id, text, heading_path,
                 token_count, page_start, page_end, char_start, char_end)
               VALUES ($1, $2, $3, 'A person arrested shall be informed.', $4, 7, 1, 1, 0, 36)""",
            cid,
            version_id,
            section_id,
            f"{short_title} > s.1",
        )
    await conn.execute(
        "INSERT INTO content.chunk_enrichment (chunk_id, keywords) VALUES ($1, '{arrest}')",
        chunk_id,
    )
    await conn.execute(
        """INSERT INTO content.ocr_correction (id, page_id, original_text, corrected_text,
             corrected_by) VALUES ($1, $2, 'arrestcd', 'arrested', $3)""",
        uuid7(),
        page_id,
        user_id,
    )
    await conn.execute(
        "INSERT INTO content.ingestion_job (id, version_id) VALUES ($1, $2)", uuid7(), version_id
    )
    await publish_version(conn, audit_tenant, seq, version_id, user_id, [chunk_id])
    return doc_id, version_id, chunk_id, draft_chunk_id


async def build_world(owner: asyncpg.Connection, tenant_id: uuid.UUID) -> World:
    user_id, unit_id, role_id, query_id, feedback_id, run_id = (uuid7() for _ in range(6))
    conversation_id = uuid7()
    query_created_at = datetime.now(UTC)
    tag = tenant_id.hex[-8:]
    seq = AuditSeq()
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        await owner.execute(
            "SELECT set_config('app.user_id', $1, true), "
            "set_config('app.include_unpublished', 'on', true)",
            str(user_id),
        )
        await owner.execute(
            "INSERT INTO identity.unit (id, tenant_id, name) VALUES ($1, $2, 'HQ')",
            unit_id,
            tenant_id,
        )
        await owner.execute(
            """INSERT INTO identity.app_user (id, tenant_id, service_number, display_name,
                 unit_id, status) VALUES ($1, $2, $3, 'Test Officer', $4, 'active')""",
            user_id,
            tenant_id,
            f"SN{tag}",
            unit_id,
        )
        await owner.execute(
            """INSERT INTO identity.role (id, tenant_id, name, permissions)
               VALUES ($1, $2, 'officer', '{ask,export.request}')""",
            role_id,
            tenant_id,
        )
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id) VALUES ($1, $2)", user_id, role_id
        )
        await audit_row(owner, tenant_id, seq, "role_change", "user_role", f"{user_id}:{role_id}")
        # A second person, so four-eyes rules (exports, publishing) can be satisfied.
        admin_id, admin_role_id = uuid7(), uuid7()
        await owner.execute(
            """INSERT INTO identity.app_user (id, tenant_id, service_number, display_name,
                 unit_id, status) VALUES ($1, $2, $3, 'Test Admin', $4, 'active')""",
            admin_id,
            tenant_id,
            f"SA{tag}",
            unit_id,
        )
        await owner.execute(
            """INSERT INTO identity.role (id, tenant_id, name, permissions)
               VALUES ($1, $2, 'tenant_admin', $3)""",
            admin_role_id,
            tenant_id,
            ["roles.assign", "units.transfer", "export.approve", "audit.queries.read_original"],
        )
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id, bootstrap) VALUES ($1, $2, true)",
            admin_id,
            admin_role_id,
        )
        await audit_row(
            owner, tenant_id, seq, "role_change", "user_role", f"{admin_id}:{admin_role_id}"
        )
        await owner.execute(
            """INSERT INTO identity.invitation (id, tenant_id, service_number, phone_hmac,
                 token_hash, otp_hash, expires_at)
               VALUES ($1, $2, $3, '\\x00', $4, '\\x00', now() + interval '48 hours')""",
            uuid7(),
            tenant_id,
            f"SN{tag}",
            uuid7().bytes,
        )
        device_id = uuid7()
        await owner.execute(
            "INSERT INTO identity.device (id, user_id, label) VALUES ($1, $2, 'phone')",
            device_id,
            user_id,
        )
        doc_id, version_id, chunk_id, draft_chunk_id = await document_tree(
            owner, tenant_id, tenant_id, seq, user_id, f"Handbook {tag}", admin_id
        )
        await owner.execute(
            """INSERT INTO content.corpus_version (id, tenant_id, number, reason)
               VALUES ($1, $2, 1, 'test')""",
            uuid7(),
            tenant_id,
        )
        await owner.execute(
            """INSERT INTO content.abbreviation (id, tenant_id, short_form, expansion)
               VALUES ($1, $2, 'CID', 'Criminal Investigations Department')""",
            uuid7(),
            tenant_id,
        )
        await owner.execute(
            """INSERT INTO content.stt_vocabulary (id, tenant_id, term, category)
               VALUES ($1, $2, 'Inspector', 'rank')""",
            uuid7(),
            tenant_id,
        )
        await owner.execute(
            """INSERT INTO activity.conversation (id, tenant_id, user_id, device_id)
               VALUES ($1, $2, $3, $4)""",
            conversation_id,
            tenant_id,
            user_id,
            device_id,
        )
        await owner.execute(
            """INSERT INTO activity.query_log (id, tenant_id, user_id, conversation_id,
                 created_at, input_mode, question_masked, question_original_enc, outcome)
               VALUES ($1, $2, $3, $4, $5, 'text', 'masked question', $6, 'answered')""",
            query_id,
            tenant_id,
            user_id,
            conversation_id,
            query_created_at,
            FAKE_CIPHERTEXT,
        )
        await owner.execute(
            """INSERT INTO activity.answer_citation (id, query_id, query_created_at,
                 sentence_index, chunk_id, version_id, quote, quote_match, verified)
               VALUES ($1, $2, $3, 0, $4, $5, 'shall be informed', true, true)""",
            uuid7(),
            query_id,
            query_created_at,
            chunk_id,
            version_id,
        )
        await owner.execute(
            """INSERT INTO activity.feedback (id, query_id, query_created_at, user_id, rating)
               VALUES ($1, $2, $3, $4, 'helpful')""",
            feedback_id,
            query_id,
            query_created_at,
            user_id,
        )
        await owner.execute(
            """INSERT INTO activity.feedback_review (id, feedback_id, status, reviewed_by)
               VALUES ($1, $2, 'open', $3)""",
            uuid7(),
            feedback_id,
            user_id,
        )
        await owner.execute(
            """INSERT INTO activity.offline_event (id, tenant_id, user_id, occurred_at, kind)
               VALUES ($1, $2, $3, now(), 'search')""",
            uuid7(),
            tenant_id,
            user_id,
        )
        export_id = uuid7()
        await owner.execute(
            """INSERT INTO activity.export_request (id, tenant_id, requested_by, scope, reason)
               VALUES ($1, $2, $3, '{"kind": "test"}', 'Test export for the world fixture')""",
            export_id,
            tenant_id,
            user_id,
        )
        await audit_row(owner, tenant_id, seq, "export_requested", "export", str(export_id))
        await owner.execute("SELECT set_config('app.user_id', $1, true)", str(admin_id))
        await owner.execute(
            """INSERT INTO activity.export_approval (id, export_id, approved_by, decision)
               VALUES ($1, $2, $3, 'approve')""",
            uuid7(),
            export_id,
            admin_id,
        )
        await audit_row(owner, tenant_id, seq, "export_approved", "export", str(export_id))
        # An investigation read by the admin (who also holds the auditor permission here).
        await audit_row(owner, tenant_id, seq, "log_read_investigation", "query", str(query_id))
        await owner.fetchval(
            "SELECT activity.read_question_original($1, $2, $3, 'CASE-0001', $4)",
            uuid7(),
            query_id,
            query_created_at,
            "World fixture read for test coverage only",
        )
        await owner.execute("SELECT set_config('app.user_id', $1, true)", str(user_id))
        await owner.execute(
            """INSERT INTO activity.eval_run (id, tenant_id, started_at, finished_at, trigger,
                 passed) VALUES ($1, $2, now(), now(), 'manual', true)""",
            run_id,
            tenant_id,
        )
        await owner.execute(
            """INSERT INTO activity.eval_result (run_id, set_name, question_id, metric, value)
               VALUES ($1, 'golden', 'q1', 'recall@8', 1.0)""",
            run_id,
        )
        await audit_row(owner, tenant_id, seq, "login")
        await owner.execute(
            """INSERT INTO audit.audit_checkpoint (id, tenant_id, last_seq, chain_hash,
                 signature, s3_key) VALUES ($1, $2, 1, $3, '\\x00', 'audit-checkpoints/x')""",
            uuid7(),
            tenant_id,
            FAKE_HASH,
        )
        # Shared national document: platform-admin context and an audit row (decision 4).
        await owner.execute("SELECT set_config('app.platform_admin', 'true', true)")
        await audit_row(owner, tenant_id, seq, "platform_admin_write")
        shared_doc, shared_version, shared_chunk, shared_draft = await document_tree(
            owner, None, tenant_id, seq, user_id, f"Shared Act {tag}", admin_id
        )
    return World(
        tenant_id=tenant_id,
        user_id=user_id,
        admin_id=admin_id,
        document_id=doc_id,
        version_id=version_id,
        chunk_id=chunk_id,
        shared_document_id=shared_doc,
        shared_version_id=shared_version,
        shared_chunk_id=shared_chunk,
        draft_chunk_id=draft_chunk_id,
        shared_draft_chunk_id=shared_draft,
        query_id=query_id,
        query_created_at=query_created_at,
        feedback_id=feedback_id,
    )


async def make_collection(
    owner: asyncpg.Connection,
    tenant_id: uuid.UUID,
    name: str,
    parent_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """A tenant collection created by the owner connection, audited like a curator's."""
    collection_id = uuid7()
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        seq = AuditSeq()
        seq.value = await owner.fetchval(
            "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", tenant_id
        )
        await owner.execute(
            "INSERT INTO content.collection (id, tenant_id, parent_id, name) "
            "VALUES ($1, $2, $3, $4)",
            collection_id,
            tenant_id,
            parent_id,
            name,
        )
        await audit_row(
            owner, tenant_id, seq, "collection_change", "collection", str(collection_id)
        )
    return collection_id


async def ensure_collection(owner: asyncpg.Connection, tenant_id: uuid.UUID, name: str) -> str:
    """A root collection called `name` in the tenant, created once (for the shared GPS tenant)."""
    async with owner.transaction():
        await set_tenant(owner, tenant_id)
        exists = await owner.fetchval(
            "SELECT count(*) FROM content.collection "
            "WHERE tenant_id = $1 AND parent_id IS NULL AND name = $2",
            tenant_id,
            name,
        )
    if not exists:
        await make_collection(owner, tenant_id, name)
    return name
