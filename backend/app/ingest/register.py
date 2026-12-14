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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.chain import AuditAction, append_audit_event
from app.core.ids import uuid7
from app.ingest.collections import collection_index, resolve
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
CollectionRef = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1700)
]
MAX_ADDED_UNITS = 64  # both lists together; matches document_added_units_check (0009)


class DocumentMetadata(BaseModel):
    """Required metadata (SPEC §6 step 1). Unknown fields are rejected, never ignored."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Line
    short_title: ShortTitle
    doc_type: DocType
    issuing_body: Line
    edition_label: Label
    edition_date: date
    # Exactly one collection: a path ("Law > Constitution") or its id. Browsing only.
    collection: CollectionRef
    classification: Classification = Classification.PUBLIC
    audience: Audience = Audience.TENANT
    # The owning unit: its whole subtree sees a unit_subtree document.
    audience_unit_id: uuid.UUID | None = None
    # Units added explicitly; no automatic upward inheritance (owner, 2026-12-13).
    # This unit only (the default kind):
    audience_added_unit_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_ADDED_UNITS)
    # This unit and every unit below it (HQ here = the whole tenant):
    audience_added_subtree_unit_ids: tuple[uuid.UUID, ...] = Field(
        default=(), max_length=MAX_ADDED_UNITS
    )
    version_label: Label = Field(default="v1")

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.audience is Audience.UNIT_SUBTREE) != (self.audience_unit_id is not None):
            raise ValueError("audience_unit_id is required for unit_subtree and only then")
        added = self.audience_added_unit_ids + self.audience_added_subtree_unit_ids
        if added and self.audience is not Audience.UNIT_SUBTREE:
            raise ValueError("added units are only for unit_subtree documents")
        if len(set(added)) != len(added):
            raise ValueError("added units list a unit twice")
        if len(added) > MAX_ADDED_UNITS:
            raise ValueError(f"at most {MAX_ADDED_UNITS} added units")
        if self.edition_date > datetime.now(UTC).date():
            raise ValueError("edition_date cannot be in the future")
        return self


class UploadNotAllowedError(PermissionError):
    pass


class ShortTitleTakenError(ValueError):
    """The short title is used by a document this uploader may not be able to see."""

    def __init__(self) -> None:
        super().__init__("This short title is already in use. Choose another.")


SHORT_TITLE_CONSTRAINT = "document_tenant_id_short_title_key"


def _is_short_title_clash(exc: IntegrityError) -> bool:
    cause = getattr(exc.orig, "__cause__", None)
    return getattr(cause, "constraint_name", None) == SHORT_TITLE_CONSTRAINT


class MetadataConflictError(ValueError):
    """A new version may not change who can read the document, or where it is filed."""

    def __init__(self) -> None:
        super().__init__(
            "This document already exists with a different classification, audience or "
            "collection. A curator with documents.decide changes those."
        )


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
    collection_id = resolve(metadata.collection, await collection_index(session))

    document_id = (
        await session.execute(
            text("SELECT id FROM content.document WHERE tenant_id = :t AND short_title = :s"),
            {"t": tenant_id, "s": metadata.short_title},
        )
    ).scalar_one_or_none()

    if document_id is not None:
        current = (
            await session.execute(
                text(
                    "SELECT classification::text, audience::text, audience_unit_id, "
                    "audience_added_unit_ids, audience_added_subtree_unit_ids, collection_id "
                    "FROM content.document WHERE id = :d"
                ),
                {"d": document_id},
            )
        ).one()
        wanted = (
            metadata.classification.value,
            metadata.audience.value,
            metadata.audience_unit_id,
            list(metadata.audience_added_unit_ids),
            list(metadata.audience_added_subtree_unit_ids),
            collection_id,
        )
        if tuple(current) != wanted:
            raise MetadataConflictError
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
        try:
            await session.execute(
                text(
                    "INSERT INTO content.document (id, tenant_id, title, short_title, doc_type, "
                    "issuing_body, classification, audience, audience_unit_id, "
                    "audience_added_unit_ids, audience_added_subtree_unit_ids, edition_label, "
                    "edition_date, created_by, collection_id) "
                    "VALUES (:id, :t, :title, :short, CAST(:doc_type AS content.doc_type), "
                    ":issuer, CAST(:cls AS content.classification), "
                    "CAST(:aud AS content.audience), :aud_unit, CAST(:aud_added AS uuid[]), "
                    "CAST(:aud_subtree AS uuid[]), :ed_label, :ed_date, :by, :collection)"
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
                    "aud_subtree": list(metadata.audience_added_subtree_unit_ids),
                    "collection": collection_id,
                    "ed_label": metadata.edition_label,
                    "ed_date": metadata.edition_date,
                    "by": uploader_id,
                },
            )
        except IntegrityError as exc:
            # Same message whether or not the uploader can see that document (rule 10).
            if _is_short_title_clash(exc):
                raise ShortTitleTakenError from None
            raise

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
            "audience_added_subtree_unit_ids": [
                str(u) for u in metadata.audience_added_subtree_unit_ids
            ],
            "collection_id": str(collection_id),
        },
    )
    return Registration(document_id, version_id, job_id, scanned.page_count, scanned.sha256, False)
