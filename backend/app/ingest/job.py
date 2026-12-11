"""Ingestion job steps run by the worker (SPEC §6). Each step appends to step_log.

Steps run as the `ingestion` system job: it has no user, so it can never publish
(owner decision 3), and it sees every audience in the tenant (M1.0g) because it must
process unit-only documents too.

Re-running a job is safe: pages already recorded are skipped, and the original is
re-checked against its SHA-256 before anything is read from it.
"""

import asyncio
import enum
import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import orjson
from sqlalchemy import text

from app.core.db import SystemJob, system_session
from app.core.ids import uuid7
from app.ingest.pages import PageText, RenderedPage, page_texts, render_pages, system_words
from app.ingest.scan import PdfRejectedError, scan_pdf
from app.storage.base import ObjectNotFoundError, ObjectStorage


class JobFailure(enum.StrEnum):
    """Stored in ingestion_job.error: fixed codes, never exception text (owner decision 2)."""

    ORIGINAL_MISSING = "original_missing"
    ORIGINAL_CHANGED = "original_changed"
    ORIGINAL_REJECTED = "original_rejected"
    PAGE_COUNT_MISMATCH = "page_count_mismatch"


class JobStateError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PageSplitResult:
    pages: int
    text_pages: int
    scanned_pages: int
    newly_stored: int


def page_image_key(
    tenant_id: uuid.UUID, document_id: uuid.UUID, version_id: uuid.UUID, page_no: int
) -> str:
    return f"pages/{tenant_id}/{document_id}/{version_id}/{page_no:04d}.png"


def _log_entry(step: str, **fields: Any) -> str:
    return orjson.dumps({"step": step, "at": datetime.now(UTC).isoformat(), **fields}).decode()


async def _set_status(
    job_id: uuid.UUID, status: str, entry: str, *, error: JobFailure | None = None
) -> None:
    async with system_session(SystemJob.INGESTION) as session:
        await session.execute(
            text(
                "UPDATE content.ingestion_job SET status = CAST(:status AS content.job_status), "
                "step_log = step_log || jsonb_build_array(CAST(:entry AS jsonb)), "
                "error = :error, "
                "started_at = coalesce(started_at, now()), "
                "finished_at = CASE WHEN :status IN ('failed', 'ready_for_review') "
                "THEN now() ELSE NULL END "
                "WHERE id = :id"
            ),
            {"id": job_id, "status": status, "entry": entry, "error": error},
        )


def _split(data: bytes) -> tuple[list[PageText], list[RenderedPage]]:
    # CPU-bound pdfium work; runs in a thread so the worker's event loop keeps going.
    return page_texts(data, system_words()), list(render_pages(data))


async def run_page_split(storage: ObjectStorage, job_id: uuid.UUID) -> PageSplitResult:
    """SPEC §6 steps 2-3: re-check the stored original, then one PNG + page row per page."""
    async with system_session(SystemJob.INGESTION) as session:
        row = (
            await session.execute(
                text(
                    "SELECT j.status, v.id, v.document_id, v.tenant_id, v.source_s3_key, "
                    "v.sha256, v.page_count FROM content.ingestion_job j "
                    "JOIN content.document_version v ON v.id = j.version_id WHERE j.id = :id"
                ),
                {"id": job_id},
            )
        ).one_or_none()
    if row is None:
        raise JobStateError("ingestion job not found")
    status, version_id, document_id, tenant_id, key, sha256, page_count = row
    if status not in ("queued", "scanning", "extracting"):
        raise JobStateError(f"page split cannot run on a job in status {status}")

    await _set_status(job_id, "scanning", _log_entry("scan", state="started"))
    try:
        data = await storage.get(key)
    except ObjectNotFoundError:
        await _set_status(
            job_id, "failed", _log_entry("scan", state="failed"), error=JobFailure.ORIGINAL_MISSING
        )
        raise
    failure: JobFailure | None = None
    if hashlib.sha256(data).hexdigest() != sha256:
        failure = JobFailure.ORIGINAL_CHANGED
    else:
        try:
            if scan_pdf(data).page_count != page_count:
                failure = JobFailure.PAGE_COUNT_MISMATCH
        except PdfRejectedError:
            failure = JobFailure.ORIGINAL_REJECTED
    if failure is not None:
        await _set_status(job_id, "failed", _log_entry("scan", state="failed"), error=failure)
        raise JobStateError(f"page split failed: {failure.value}")

    texts, images = await asyncio.to_thread(_split, data)
    newly_stored = 0
    for page_text, image in zip(texts, images, strict=True):
        image_key = page_image_key(tenant_id, document_id, version_id, image.page_no)
        async with system_session(SystemJob.INGESTION) as session:
            inserted = (
                await session.execute(
                    text(
                        "INSERT INTO content.page (id, version_id, page_no, image_s3_key, "
                        "has_text_layer) VALUES (:id, :v, :n, :key, :text_layer) "
                        "ON CONFLICT (version_id, page_no) DO NOTHING RETURNING id"
                    ),
                    {
                        "id": uuid7(),
                        "v": version_id,
                        "n": image.page_no,
                        "key": image_key,
                        "text_layer": page_text.has_text_layer,
                    },
                )
            ).scalar_one_or_none()
            if inserted is not None:
                # Inside the page's transaction: a failed put rolls the row back.
                await storage.put(image_key, image.png, "image/png")
                newly_stored += 1

    text_pages = sum(1 for t in texts if t.has_text_layer)
    result = PageSplitResult(len(texts), text_pages, len(texts) - text_pages, newly_stored)
    await _set_status(
        job_id,
        "extracting",
        _log_entry(
            "page_split",
            state="done",
            pages=result.pages,
            text_pages=result.text_pages,
            scanned_pages=result.scanned_pages,
            newly_stored=result.newly_stored,
        ),
    )
    return result
