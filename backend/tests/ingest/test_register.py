"""SPEC §6 step 1; M1 acceptance: re-running on the same file creates no duplicate version."""

import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest
from pydantic import ValidationError

from app.core.db import TenantContext, tenant_session
from app.ingest.collections import CollectionError
from app.ingest.register import (
    DocumentMetadata,
    MetadataConflictError,
    Registration,
    ShortTitleTakenError,
    UploadNotAllowedError,
    original_key,
    register_upload,
)
from app.ingest.scan import PdfRejectedError
from app.storage.local import LocalStorage
from tests.conftest import active_user, new_tenant, set_tenant
from tests.ingest.pdfs import text_pdf
from tests.world import AuditSeq, audit_row, make_collection

pytestmark = pytest.mark.integration

UNIT_X = uuid.uuid4()
PAGE = [
    "4. Powers of arrest",
    "(1) A police officer may arrest without warrant a person who commits an offence",
]


def metadata(**overrides: object) -> DocumentMetadata:
    fields: dict[str, object] = {
        "title": "Police Service Handbook",
        "short_title": "Handbook",
        "doc_type": "handbook",
        "issuing_body": "Ghana Police Service",
        "edition_label": "2nd edition",
        "edition_date": date(2019, 6, 1),
        "collection": "Manuals",
        **overrides,
    }
    return DocumentMetadata.model_validate(fields)


async def grant(
    owner: asyncpg.Connection, tenant: uuid.UUID, user: uuid.UUID, permissions: list[str]
) -> None:
    """Give `user` the curator role (created with `permissions` if the tenant lacks one)."""
    async with owner.transaction():
        await set_tenant(owner, tenant)
        # Reuse the tenant's curator role (GPS has the seeded one); role names are fixed.
        role_id = await owner.fetchval(
            "SELECT id FROM identity.role WHERE tenant_id = $1 AND name = 'curator'", tenant
        )
        if role_id is None:
            role_id = uuid.uuid4()
            await owner.execute(
                "INSERT INTO identity.role (id, tenant_id, name, permissions) "
                "VALUES ($1, $2, 'curator', $3)",
                role_id,
                tenant,
                permissions,
            )
        await owner.execute(
            "INSERT INTO identity.user_role (user_id, role_id) VALUES ($1, $2)", user, role_id
        )
        seq = AuditSeq()
        seq.value = await owner.fetchval(
            "SELECT coalesce(max(seq), 0) FROM audit.audit_event WHERE tenant_id = $1", tenant
        )
        await audit_row(owner, tenant, seq, "role_change", "user_role", f"{user}:{role_id}")


@pytest.fixture
async def tenant(owner: asyncpg.Connection) -> uuid.UUID:
    tenant_id = await new_tenant(owner)
    await make_collection(owner, tenant_id, "Manuals")
    return tenant_id


@pytest.fixture
async def curator(owner: asyncpg.Connection, tenant: uuid.UUID) -> uuid.UUID:
    user = await active_user(owner, tenant)
    await grant(owner, tenant, user, ["documents.upload"])
    return user


def stored_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path, b"k" * 32)


async def register(
    tenant: uuid.UUID, user: uuid.UUID, storage: LocalStorage, data: bytes, **meta: object
) -> Registration:
    async with tenant_session(TenantContext(tenant_id=tenant, user_id=user)) as session:
        return await register_upload(
            session, storage, uploader_id=user, metadata=metadata(**meta), data=data
        )


async def counts(owner: asyncpg.Connection, tenant: uuid.UUID) -> dict[str, int]:
    async with owner.transaction():
        await set_tenant(owner, tenant)
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        return {
            # Table names are the fixed literals below.
            t: await owner.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", tenant)  # noqa: S608
            for t in (
                "content.document",
                "content.document_version",
                "content.ingestion_job",
                "audit.audit_event",
            )
        }


async def test_register_creates_document_version_job_original_and_audit(
    owner: asyncpg.Connection, tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    data = text_pdf([PAGE, PAGE, PAGE])
    before = await counts(owner, tenant)
    reg = await register(tenant, curator, storage, data)
    assert not reg.duplicate
    assert reg.page_count == 3
    assert await storage.get(original_key(tenant, reg.document_id, reg.version_id)) == data
    async with owner.transaction():
        await set_tenant(owner, tenant)
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        version = await owner.fetchrow(
            "SELECT uploaded_by, sha256, page_count, source_s3_key, status "
            "FROM content.document_version WHERE id = $1",
            reg.version_id,
        )
        job_status = await owner.fetchval(
            "SELECT status FROM content.ingestion_job WHERE id = $1", reg.job_id
        )
        audit = await owner.fetchrow(
            "SELECT actor_id, detail FROM audit.audit_event "
            "WHERE action = 'upload' AND target_id = $1",
            str(reg.version_id),
        )
    assert version["uploaded_by"] == curator
    assert version["sha256"] == reg.sha256
    assert version["page_count"] == 3
    assert version["status"] == "draft"
    assert job_status == "queued"
    assert audit["actor_id"] == curator
    after = await counts(owner, tenant)
    assert {k: after[k] - before[k] for k in after} == dict.fromkeys(after, 1)


async def test_same_file_again_is_idempotent(
    owner: asyncpg.Connection, tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    data = text_pdf([PAGE])
    first = await register(tenant, curator, storage, data)
    before = await counts(owner, tenant)
    again = await register(tenant, curator, storage, data)
    assert again.duplicate
    assert (again.document_id, again.version_id, again.job_id) == (
        first.document_id,
        first.version_id,
        first.job_id,
    )
    assert await counts(owner, tenant) == before


async def test_new_file_for_same_document_is_a_new_version(
    tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    first = await register(tenant, curator, storage, text_pdf([PAGE]))
    second = await register(tenant, curator, storage, text_pdf([PAGE, PAGE]), version_label="v2")
    assert second.document_id == first.document_id
    assert second.version_id != first.version_id
    assert not second.duplicate


async def test_uploader_needs_documents_upload(
    owner: asyncpg.Connection, tenant: uuid.UUID, storage: LocalStorage, tmp_path: Path
) -> None:
    officer = await active_user(owner, tenant)
    before = await counts(owner, tenant)
    with pytest.raises(UploadNotAllowedError):
        await register(tenant, officer, storage, text_pdf([PAGE]))
    assert await counts(owner, tenant) == before
    assert not stored_files(tmp_path)


async def test_rejected_file_leaves_nothing_behind(
    owner: asyncpg.Connection,
    tenant: uuid.UUID,
    curator: uuid.UUID,
    storage: LocalStorage,
    tmp_path: Path,
) -> None:
    before = await counts(owner, tenant)
    with pytest.raises(PdfRejectedError):
        await register(tenant, curator, storage, text_pdf([PAGE], encrypt=True))
    assert await counts(owner, tenant) == before
    assert not stored_files(tmp_path)


async def test_unit_document_with_added_units_is_recorded_and_audited(
    owner: asyncpg.Connection, tenant: uuid.UUID, storage: LocalStorage
) -> None:
    async with owner.transaction():
        await set_tenant(owner, tenant)
        hq, region = uuid.uuid4(), uuid.uuid4()
        await owner.execute(
            "INSERT INTO identity.unit (id, tenant_id, parent_id, name) VALUES "
            "($1, $3, NULL, 'HQ'), ($2, $3, $1, 'Region A')",
            hq,
            region,
            tenant,
        )
        uploader = uuid.uuid4()
        await owner.execute(
            "INSERT INTO identity.app_user (id, tenant_id, service_number, display_name, "
            "unit_id, status) VALUES ($1, $2, $3, 'Curator', $4, 'active')",
            uploader,
            tenant,
            "C" + uploader.hex[-12:],
            region,
        )
    await grant(owner, tenant, uploader, ["documents.upload"])
    reg = await register(
        tenant,
        uploader,
        storage,
        text_pdf([PAGE]),
        audience="unit_subtree",
        audience_unit_id=region,
        audience_added_unit_ids=[hq],
    )
    async with owner.transaction():
        await set_tenant(owner, tenant)
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        doc = await owner.fetchrow(
            "SELECT audience, audience_unit_id, audience_added_unit_ids "
            "FROM content.document WHERE id = $1",
            reg.document_id,
        )
        detail = await owner.fetchval(
            "SELECT detail FROM audit.audit_event WHERE action = 'upload' AND target_id = $1",
            str(reg.version_id),
        )
    assert (doc["audience"], doc["audience_unit_id"]) == ("unit_subtree", region)
    assert doc["audience_added_unit_ids"] == [hq]
    assert '"audience_added_unit_ids": ["' + str(hq) + '"]' in detail


# ---- metadata validation (no database) ------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": "   "},
        {"short_title": "../etc"},
        {"doc_type": "novel"},
        {"classification": "secret"},
        {"edition_date": datetime.now(UTC).date() + timedelta(days=1)},
        {"audience": "unit_subtree"},
        {"audience_unit_id": uuid.uuid4()},
        {"uploaded_by": str(uuid.uuid4())},
        {"audience_added_unit_ids": [str(uuid.uuid4())]},
        {
            "audience": "unit_subtree",
            "audience_unit_id": str(uuid.uuid4()),
            "audience_added_unit_ids": [str(UNIT_X)] * 2,
        },
        {
            "audience": "unit_subtree",
            "audience_unit_id": str(uuid.uuid4()),
            "audience_added_unit_ids": [str(uuid.uuid4()) for _ in range(65)],
        },
    ],
    ids=[
        "blank-title",
        "path-short-title",
        "doc-type",
        "classification",
        "future-edition",
        "unit-without-unit",
        "unit-without-audience",
        "unknown-field",
        "added-units-on-tenant-document",
        "added-unit-twice",
        "too-many-added-units",
    ],
)
def test_bad_metadata_is_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        metadata(**overrides)


async def test_new_version_cannot_change_audience_or_collection(
    owner: asyncpg.Connection, tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    await make_collection(owner, tenant, "Other shelf")
    await register(tenant, curator, storage, text_pdf([PAGE]))
    with pytest.raises(MetadataConflictError):
        await register(tenant, curator, storage, text_pdf([PAGE, PAGE]), collection="Other shelf")
    with pytest.raises(MetadataConflictError):
        await register(
            tenant, curator, storage, text_pdf([PAGE, PAGE]), classification="restricted"
        )


async def test_unknown_collection_is_rejected(
    tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    with pytest.raises(CollectionError, match="no collection has this path"):
        await register(tenant, curator, storage, text_pdf([PAGE]), collection="Law > Acts")


async def test_short_title_of_a_hidden_document_gets_a_fixed_message(
    owner: asyncpg.Connection, tenant: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    async with owner.transaction():
        await set_tenant(owner, tenant)
        region = uuid.uuid4()
        await owner.execute(
            "INSERT INTO identity.unit (id, tenant_id, name) VALUES ($1, $2, 'Region A')",
            region,
            tenant,
        )
        unit_uploader = uuid.uuid4()
        await owner.execute(
            "INSERT INTO identity.app_user (id, tenant_id, service_number, display_name, "
            "unit_id, status) VALUES ($1, $2, $3, 'Curator A', $4, 'active')",
            unit_uploader,
            tenant,
            "C" + unit_uploader.hex[-12:],
            region,
        )
    await grant(owner, tenant, unit_uploader, ["documents.upload"])
    await register(
        tenant,
        unit_uploader,
        storage,
        text_pdf([PAGE]),
        audience="unit_subtree",
        audience_unit_id=region,
    )
    # `curator` has no unit, so cannot see that document; the clash must not say more.
    with pytest.raises(ShortTitleTakenError) as caught:
        await register(tenant, curator, storage, text_pdf([PAGE, PAGE]))
    assert str(caught.value) == "This short title is already in use. Choose another."
