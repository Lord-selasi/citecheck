"""SPEC §6 step 1 (Register) and the start of the ingestion job.

Used by `make ingest` now and by POST /v1/admin/documents once logins exist (M3). The file
is scanned (step 2) before anything is stored, so an unscanned file never reaches storage
and no quarantine prefix is needed. Re-uploading the same bytes for the same document is
idempotent: the existing version and job are returned and nothing new is written.
"""

import enum
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.chain import AuditAction, append_audit_event
from app.core.ids import uuid7
from app.ingest.scan import ScannedPdf, scan_pdf
from app.storage.base import ObjectStorage


class DocType(enum.StrEnum):
    CONSTITUTION = "constitution"
    ACT = "act"
    REGULATION = "regulation"
    HANDBOOK = "handbook"
    STANDING_ORDER = "standing_order"
    CIRCULAR = "circular"
    SOP = "sop"
    FORM_GUIDE = "form_guide"


class Classification(enum.StrEnum):
    PUBLIC = "public"
    RESTRICTED = "restricted"
    CONFIDENTIAL = "confidential"


class Audience(enum.StrEnum):
    TENANT = "tenant"
    UNIT_SUBTREE = "unit_subtree"


Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
ShortTitle = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=2,
        max_length=60,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9 .()&/-]*$",
    ),
]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
MAX_ADDED_UNITS = 64  # matches document_added_units_check (migration 0008)


class DocumentMetadata(BaseModel):
    """Required metadata (SPEC §6 step 1). Unknown fields are rejected, never ignored."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Line
    short_title: ShortTitle
    doc_type: DocType
    issuing_body: Line
    edition_label: Label
    edition_date: date
    classification: Classification = Classification.PUBLIC
    audience: Audience = Audience.TENANT
    # The owning unit: its whole subtree sees a unit_subtree document.
    audience_unit_id: uuid.UUID | None = None
    # Units added explicitly (HQ, for example); each grants its own members only. No
    # automatic upward inheritance (owner, 2026-12-13).
    audience_added_unit_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_ADDED_UNITS)
    version_label: Label = Field(default="v1")

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.audience is Audience.UNIT_SUBTREE) != (self.audience_unit_id is not None):
            raise ValueError("audience_unit_id is required for unit_subtree and only then")
        if self.audience_added_unit_ids and self.audience is not Audience.UNIT_SUBTREE:
            raise ValueError("audience_added_unit_ids is only for unit_subtree documents")
        if len(set(self.audience_added_unit_ids)) != len(self.audience_added_unit_ids):
            raise ValueError("audience_added_unit_ids lists a unit twice")
        if self.edition_date > datetime.now(UTC).date():
            raise ValueError("edition_date cannot be in the future")
        return self


class UploadNotAllowedError(PermissionError):
    pass


@dataclass(frozen=True, slots=True)
class Registration:
    document_id: uuid.UUID
    version_id: uuid.UUID
    job_id: uuid.UUID
    page_count: int
    sha256: str
    duplicate: bool


def original_key(tenant_id: uuid.UUID, document_id: uuid.UUID, version_id: uuid.UUID) -> str:
    return f"originals/{tenant_id}/{document_id}/{version_id}.pdf"


async def _current_tenant(session: AsyncSession) -> uuid.UUID:
    tenant = (await session.execute(text("SELECT app.current_tenant()"))).scalar_one()
    if not isinstance(tenant, uuid.UUID):
        raise UploadNotAllowedError("no tenant context")
    return tenant


async def register_upload(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    uploader_id: uuid.UUID,
    metadata: DocumentMetadata,
    data: bytes,
) -> Registration:
    """Scan, deduplicate, store the original and queue the job, in the caller's transaction.

    The session must be a tenant session acting as `uploader_id`; the database checks that
    uploaded_by is the acting user (M1.0e) and the audience rules (M1.0g).
    """
    scanned: ScannedPdf = scan_pdf(data)
    allowed = (
        await session.execute(
            text("SELECT app.user_has_permission(:u, 'documents.upload')"), {"u": uploader_id}
        )
    ).scalar_one()
    if allowed is not True:
        raise UploadNotAllowedError("the uploader may not upload documents")
    tenant_id = await _current_tenant(session)

    document_id = (
        await session.execute(
            text("SELECT id FROM content.document WHERE tenant_id = :t AND short_title = :s"),
            {"t": tenant_id, "s": metadata.short_title},
        )
    ).scalar_one_or_none()

    if document_id is not None:
        existing = (
            await session.execute(
                text(
                    "SELECT v.id, j.id FROM content.document_version v "
                    "JOIN content.ingestion_job j ON j.version_id = v.id "
                    "WHERE v.document_id = :d AND v.sha256 = :h ORDER BY j.id LIMIT 1"
                ),
                {"d": document_id, "h": scanned.sha256},
            )
        ).one_or_none()
        if existing is not None:
            return Registration(
                document_id, existing[0], existing[1], scanned.page_count, scanned.sha256, True
            )
    else:
        document_id = uuid7()
        await session.execute(
            text(
                "INSERT INTO content.document (id, tenant_id, title, short_title, doc_type, "
                "issuing_body, classification, audience, audience_unit_id, "
                "audience_added_unit_ids, edition_label, edition_date, created_by) "
                "VALUES (:id, :t, :title, :short, CAST(:doc_type AS content.doc_type), "
                ":issuer, CAST(:cls AS content.classification), "
                "CAST(:aud AS content.audience), :aud_unit, CAST(:aud_added AS uuid[]), "
                ":ed_label, :ed_date, :by)"
            ),
            {
                "id": document_id,
                "t": tenant_id,
                "title": metadata.title,
                "short": metadata.short_title,
                "doc_type": metadata.doc_type.value,
                "issuer": metadata.issuing_body,
                "cls": metadata.classification.value,
                "aud": metadata.audience.value,
                "aud_unit": metadata.audience_unit_id,
                "aud_added": list(metadata.audience_added_unit_ids),
                "ed_label": metadata.edition_label,
                "ed_date": metadata.edition_date,
                "by": uploader_id,
            },
        )

    version_id, job_id = uuid7(), uuid7()
    key = original_key(tenant_id, document_id, version_id)
    await session.execute(
        text(
            "INSERT INTO content.document_version (id, document_id, version_label, "
            "source_s3_key, sha256, page_count, uploaded_by) "
            "VALUES (:id, :doc, :label, :key, :sha, :pages, :by)"
        ),
        {
            "id": version_id,
            "doc": document_id,
            "label": metadata.version_label,
            "key": key,
            "sha": scanned.sha256,
            "pages": scanned.page_count,
            "by": uploader_id,
        },
    )
    await session.execute(
        text("INSERT INTO content.ingestion_job (id, version_id) VALUES (:id, :v)"),
        {"id": job_id, "v": version_id},
    )
    # Stored last: if this fails the transaction rolls back and no row points at nothing.
    # A failure after this (at commit) leaves an unreferenced object, which is harmless.
    await storage.put(key, data, "application/pdf")
    await append_audit_event(
        session,
        action=AuditAction.UPLOAD,
        actor_id=uploader_id,
        target_type="document_version",
        target_id=str(version_id),
        detail={
            "document_id": str(document_id),
            "short_title": metadata.short_title,
            "sha256": scanned.sha256,
            "page_count": scanned.page_count,
            "edition_label": metadata.edition_label,
            "edition_date": metadata.edition_date.isoformat(),
            "classification": metadata.classification.value,
            "audience": metadata.audience.value,
            "audience_unit_id": None
            if metadata.audience_unit_id is None
            else str(metadata.audience_unit_id),
            "audience_added_unit_ids": [str(u) for u in metadata.audience_added_unit_ids],
        },
    )
    return Registration(document_id, version_id, job_id, scanned.page_count, scanned.sha256, False)
