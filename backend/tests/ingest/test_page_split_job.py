"""SPEC §6 steps 2-3 as a worker job: page images, page rows, status and step log."""

import json
import uuid
from pathlib import Path

import asyncpg
import pytest

from app.core.db import TenantContext, tenant_session
from app.ingest.job import JobStateError, page_image_key, run_page_split
from app.ingest.register import DocumentMetadata, Registration, original_key, register_upload
from app.storage.local import LocalStorage
from tests.conftest import active_user, set_tenant
from tests.ingest.pdfs import merge_pdfs, scanned_pdf, text_pdf
from tests.ingest.test_register import grant
from tests.world import ensure_collection

JOB_COLLECTION = "Page split tests"

pytestmark = pytest.mark.integration

PAGE = [
    "4. Powers of arrest",
    "(1) A police officer may arrest without warrant a person who commits an offence in",
    "the presence of the officer, or whom the officer reasonably suspects of having",
    "committed an offence, and shall inform that person of the reason for the arrest.",
]


@pytest.fixture
async def gps(owner: asyncpg.Connection) -> uuid.UUID:
    tenant: uuid.UUID = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    return tenant


@pytest.fixture
async def curator(owner: asyncpg.Connection, gps: uuid.UUID) -> uuid.UUID:
    user = await active_user(owner, gps)
    await grant(owner, gps, user, ["documents.upload"])
    await ensure_collection(owner, gps, JOB_COLLECTION)
    return user


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path, b"k" * 32)


async def upload(
    gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage, data: bytes
) -> Registration:
    meta = DocumentMetadata.model_validate(
        {
            "title": "Criminal Procedure Act",
            "short_title": f"CPA {uuid.uuid4().hex[:8]}",
            "doc_type": "act",
            "issuing_body": "Parliament of Ghana",
            "edition_label": "Act 30",
            "edition_date": "1960-01-01",
            "collection": JOB_COLLECTION,
        }
    )
    async with tenant_session(TenantContext(tenant_id=gps, user_id=curator)) as session:
        return await register_upload(
            session, storage, uploader_id=curator, metadata=meta, data=data
        )


async def job_row(owner: asyncpg.Connection, gps: uuid.UUID, job_id: uuid.UUID) -> asyncpg.Record:
    async with owner.transaction():
        await set_tenant(owner, gps)
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        row: asyncpg.Record = await owner.fetchrow(
            "SELECT status, error, step_log, started_at, finished_at "
            "FROM content.ingestion_job WHERE id = $1",
            job_id,
        )
    return row


async def page_rows(
    owner: asyncpg.Connection, gps: uuid.UUID, version_id: uuid.UUID
) -> list[asyncpg.Record]:
    async with owner.transaction():
        await set_tenant(owner, gps)
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        rows: list[asyncpg.Record] = await owner.fetch(
            "SELECT page_no, has_text_layer, image_s3_key FROM content.page "
            "WHERE version_id = $1 ORDER BY page_no",
            version_id,
        )
    return rows


async def test_page_split_stores_images_and_flags_scanned_pages(
    owner: asyncpg.Connection, gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    data = merge_pdfs(text_pdf([PAGE, PAGE]), scanned_pdf(PAGE))
    reg = await upload(gps, curator, storage, data)
    result = await run_page_split(storage, reg.job_id)
    assert (result.pages, result.text_pages, result.scanned_pages) == (3, 2, 1)
    assert result.newly_stored == 3

    rows = await page_rows(owner, gps, reg.version_id)
    assert [(r["page_no"], r["has_text_layer"]) for r in rows] == [
        (1, True),
        (2, True),
        (3, False),
    ]
    for r in rows:
        expected = page_image_key(gps, reg.document_id, reg.version_id, r["page_no"])
        assert r["image_s3_key"] == expected
        assert (await storage.get(expected)).startswith(b"\x89PNG")

    job = await job_row(owner, gps, reg.job_id)
    assert job["status"] == "extracting"
    assert job["error"] is None
    assert job["started_at"] is not None
    steps = [entry["step"] for entry in json.loads(job["step_log"])]
    assert steps == ["scan", "page_split"]


async def test_rerun_is_idempotent(
    owner: asyncpg.Connection, gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    reg = await upload(gps, curator, storage, text_pdf([PAGE, PAGE]))
    await run_page_split(storage, reg.job_id)
    again = await run_page_split(storage, reg.job_id)
    assert again.newly_stored == 0
    assert len(await page_rows(owner, gps, reg.version_id)) == 2


async def test_changed_original_fails_the_job(
    owner: asyncpg.Connection, gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    reg = await upload(gps, curator, storage, text_pdf([PAGE]))
    key = original_key(gps, reg.document_id, reg.version_id)
    await storage.put(key, text_pdf([PAGE, PAGE]), "application/pdf")
    with pytest.raises(JobStateError, match="original_changed"):
        await run_page_split(storage, reg.job_id)
    job = await job_row(owner, gps, reg.job_id)
    assert (job["status"], job["error"]) == ("failed", "original_changed")
    assert job["finished_at"] is not None
    assert await page_rows(owner, gps, reg.version_id) == []


async def test_failed_job_does_not_run_again(
    gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage
) -> None:
    reg = await upload(gps, curator, storage, text_pdf([PAGE]))
    key = original_key(gps, reg.document_id, reg.version_id)
    await storage.put(key, text_pdf([PAGE, PAGE]), "application/pdf")
    with pytest.raises(JobStateError):
        await run_page_split(storage, reg.job_id)
    with pytest.raises(JobStateError, match="status failed"):
        await run_page_split(storage, reg.job_id)
