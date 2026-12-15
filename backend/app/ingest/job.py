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
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import orjson
from sqlalchemy import text

from app.core.db import SystemJob, system_session
from app.core.ids import uuid7
from app.ingest.checks import CheckReport, checks_key, run_checks
from app.ingest.extraction import ExtractionFailedError, PageExtraction, extraction_key
from app.ingest.pages import (
    RENDER_DPI,
    PageText,
    RenderedPage,
    page_texts,
    render_pages,
    system_words,
)
from app.ingest.scan import PdfRejectedError, scan_pdf
from app.storage.base import ObjectNotFoundError, ObjectStorage

if TYPE_CHECKING:
    from app.ingest.docling_engine import DoclingEngine


class JobFailure(enum.StrEnum):
    """Stored in ingestion_job.error: fixed codes, never exception text (owner decision 2)."""

    ORIGINAL_MISSING = "original_missing"
    ORIGINAL_CHANGED = "original_changed"
    ORIGINAL_REJECTED = "original_rejected"
    PAGE_COUNT_MISMATCH = "page_count_mismatch"
    EXTRACTION_FAILED = "extraction_failed"
    EXTRACTION_MISSING = "extraction_missing"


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


# ---- SPEC §6 steps 4-5: extraction ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    pages: int
    text_pages: int
    ocr_pages: int
    flagged_pages: int  # OCR pages below the confidence threshold
    newly_extracted: int
    check_findings: int  # targeted checks (SPEC §6 step 6)
    check_pages: int  # pages with at least one finding
    review_pages: int  # pages that need curator sign-off: either of the above


@lru_cache(maxsize=1)
def docling_engine(artifacts_path: str) -> "DoclingEngine":
    """One engine per worker process: loading the models takes several seconds."""
    from app.ingest.docling_engine import DoclingEngine  # worker-only dependency

    return DoclingEngine(artifacts_path)


async def _record_extraction(
    storage: ObjectStorage,
    key: str,
    page_id: uuid.UUID,
    extraction: PageExtraction,
) -> None:
    async with system_session(SystemJob.INGESTION) as session:
        # The object first, inside the row's transaction: a failed put rolls the row back,
        # and a row marked extracted always has its object.
        await storage.put(key, extraction.model_dump_json().encode(), "application/json")
        await session.execute(
            text(
                "UPDATE content.page SET ocr_engine = :engine, ocr_confidence = :confidence "
                "WHERE id = :id"
            ),
            {
                "id": page_id,
                "engine": extraction.engine,
                "confidence": extraction.ocr_confidence,
            },
        )


async def run_extraction(
    storage: ObjectStorage,
    job_id: uuid.UUID,
    *,
    engine: "DoclingEngine",
    ocr_confidence_min: float,
) -> ExtractionResult:
    """Text-layer pages through Docling, scanned pages through cleaning + Docling OCR.

    Pages already extracted (ocr_engine set) are skipped, so a re-run after an interruption
    continues where it stopped. The targeted checks then run over every page. Ends in
    needs_ocr_review when any OCR page scores below `ocr_confidence_min` (owner quality
    gate, 2026-12-13) or any check flags a page, else chunking.
    """
    async with system_session(SystemJob.INGESTION) as session:
        row = (
            await session.execute(
                text(
                    "SELECT j.status, v.id, v.document_id, v.tenant_id, v.source_s3_key, "
                    "v.sha256 FROM content.ingestion_job j "
                    "JOIN content.document_version v ON v.id = j.version_id WHERE j.id = :id"
                ),
                {"id": job_id},
            )
        ).one_or_none()
        if row is None:
            raise JobStateError("ingestion job not found")
        status, version_id, document_id, tenant_id, key, sha256 = row
        if status != "extracting":
            raise JobStateError(f"extraction cannot run on a job in status {status}")
        pages = (
            await session.execute(
                text(
                    "SELECT id, page_no, image_s3_key, has_text_layer, ocr_engine IS NOT NULL "
                    "FROM content.page WHERE version_id = :v ORDER BY page_no"
                ),
                {"v": version_id},
            )
        ).all()
    if not pages:
        raise JobStateError("extraction needs the page split first")

    await _set_status(job_id, "extracting", _log_entry("extract", state="started"))
    todo_text = [p for p in pages if p[3] and not p[4]]
    todo_ocr = [p for p in pages if not p[3] and not p[4]]
    newly = 0

    if todo_text:
        try:
            data = await storage.get(key)
        except ObjectNotFoundError:
            await _set_status(
                job_id,
                "failed",
                _log_entry("extract", state="failed"),
                error=JobFailure.ORIGINAL_MISSING,
            )
            raise
        if hashlib.sha256(data).hexdigest() != sha256:
            await _set_status(
                job_id,
                "failed",
                _log_entry("extract", state="failed"),
                error=JobFailure.ORIGINAL_CHANGED,
            )
            raise JobStateError(f"extraction failed: {JobFailure.ORIGINAL_CHANGED.value}")
        by_no = {p[1]: p for p in todo_text}
        try:
            extracted = await asyncio.to_thread(engine.text_pages, data, sorted(by_no))
        except ExtractionFailedError:
            await _set_status(
                job_id,
                "failed",
                _log_entry("extract", state="failed"),
                error=JobFailure.EXTRACTION_FAILED,
            )
            raise
        for extraction in extracted:
            page = by_no[extraction.page_no]
            await _record_extraction(
                storage,
                extraction_key(tenant_id, document_id, version_id, extraction.page_no),
                page[0],
                extraction,
            )
            newly += 1

    for page in todo_ocr:
        png = await storage.get(page[2])
        try:
            extraction = await asyncio.to_thread(engine.ocr_page, page[1], png, RENDER_DPI)
        except ExtractionFailedError:
            await _set_status(
                job_id,
                "failed",
                _log_entry("extract", state="failed", page_no=page[1]),
                error=JobFailure.EXTRACTION_FAILED,
            )
            raise
        await _record_extraction(
            storage,
            extraction_key(tenant_id, document_id, version_id, page[1]),
            page[0],
            extraction,
        )
        newly += 1

    async with system_session(SystemJob.INGESTION) as session:
        low_confidence = set(
            (
                await session.execute(
                    text(
                        "SELECT page_no FROM content.page WHERE version_id = :v "
                        "AND NOT has_text_layer AND ocr_confidence < :min"
                    ),
                    {"v": version_id, "min": ocr_confidence_min},
                )
            ).scalars()
        )
    try:
        report = await _run_checks(
            storage,
            (tenant_id, document_id, version_id),
            [p[1] for p in pages],
            ocr_confidence_min,
        )
    except ObjectNotFoundError:
        await _set_status(
            job_id,
            "failed",
            _log_entry("checks", state="failed"),
            error=JobFailure.EXTRACTION_MISSING,
        )
        raise
    checked = set(report.flagged_pages)
    await _set_status(
        job_id,
        "extracting",
        _log_entry(
            "checks",
            state="done",
            findings=len(report.findings),
            by_check=dict(sorted(Counter(f.check.value for f in report.findings).items())),
            flagged_pages=sorted(checked),
        ),
    )
    review = low_confidence | checked
    text_pages = sum(1 for p in pages if p[3])
    result = ExtractionResult(
        pages=len(pages),
        text_pages=text_pages,
        ocr_pages=len(pages) - text_pages,
        flagged_pages=len(low_confidence),
        newly_extracted=newly,
        check_findings=len(report.findings),
        check_pages=len(checked),
        review_pages=len(review),
    )
    await _set_status(
        job_id,
        "needs_ocr_review" if review else "chunking",
        _log_entry(
            "extract",
            state="done",
            pages=result.pages,
            text_pages=result.text_pages,
            ocr_pages=result.ocr_pages,
            flagged_pages=result.flagged_pages,
            newly_extracted=result.newly_extracted,
            ocr_confidence_min=ocr_confidence_min,
            review_pages=sorted(review),
        ),
    )
    return result


async def _run_checks(
    storage: ObjectStorage,
    ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
    page_nos: list[int],
    confidence_min: float,
) -> CheckReport:
    """SPEC §6 step 6 over every stored page of the version; the report is stored next to
    the pages for the review screen. Numbering runs across pages, so all pages are read."""
    extractions = [
        PageExtraction.model_validate_json(await storage.get(extraction_key(*ids, page_no)))
        for page_no in page_nos
    ]
    report = await asyncio.to_thread(run_checks, extractions, confidence_min=confidence_min)
    await storage.put(checks_key(*ids), report.model_dump_json().encode(), "application/json")
    return report


async def job_status(job_id: uuid.UUID) -> str:
    async with system_session(SystemJob.INGESTION) as session:
        status = (
            await session.execute(
                text("SELECT status::text FROM content.ingestion_job WHERE id = :id"),
                {"id": job_id},
            )
        ).scalar_one_or_none()
    if status is None:
        raise JobStateError("ingestion job not found")
    return str(status)
