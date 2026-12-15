"""SPEC §6 steps 4-5: Docling extraction for text pages, cleaning + Docling OCR for scans.

Runs in the worker image, which has Docling and the model weights (offline).
"""

import io
import json
import uuid
from pathlib import Path

import asyncpg
import pytest
from PIL import Image

from app.core.config import get_settings
from app.ingest.checks import Check, CheckReport, checks_key
from app.ingest.docling_engine import DoclingEngine, _runs
from app.ingest.extraction import PageExtraction, Source, extraction_key
from app.ingest.job import JobStateError, docling_engine, run_extraction, run_page_split
from app.ingest.pages import RENDER_DPI, render_pages
from app.ingest.preprocess import clean_scan, decode_gray, skew_angle
from app.storage.local import LocalStorage
from tests.ingest.pdfs import merge_pdfs, realistic_scan_pdf, text_pdf
from tests.ingest.test_page_split_job import job_row, upload

TEXT_PAGE = [
    "1. Powers of arrest",
    "(1) A police officer may arrest without warrant a person who commits an offence in",
    "the presence of the officer.",
]
SCAN_LINES = [
    "2. Detention",
    "(1) A person arrested shall be brought before a court within forty-eight hours.",
    "(2) Subject to subsection (1), the officer shall record the time of arrest.",
]


@pytest.fixture(scope="session")
def engine() -> DoclingEngine:
    return docling_engine(get_settings().docling_artifacts_path)


def page_png(pdf: bytes) -> bytes:
    return next(iter(render_pages(pdf))).png


def all_text(extraction: PageExtraction) -> str:
    return " ".join(
        " ".join(filter(None, [block.marker, block.text])) for block in extraction.blocks
    )


# ---- pure helpers --------------------------------------------------------------------


def test_runs_are_contiguous_and_bounded() -> None:
    assert list(_runs([5, 1, 2, 3, 7, 8])) == [(1, 3), (5, 5), (7, 8)]
    assert list(_runs(list(range(1, 61)), max_pages=25)) == [(1, 25), (26, 50), (51, 60)]


@pytest.mark.parametrize("angle", [-2.0, 1.5, 3.0])
def test_skew_is_measured_and_corrected(angle: float) -> None:
    png = page_png(realistic_scan_pdf(SCAN_LINES, angle=angle))
    image = decode_gray(png)
    # The correction rotates back by the page's skew.
    assert abs(skew_angle(image) + angle) <= 0.5


def test_blank_page_has_no_skew_and_survives_cleaning() -> None:
    png = page_png(realistic_scan_pdf([], blank=True))
    image = decode_gray(png)
    assert skew_angle(image) == 0.0
    assert clean_scan(png).shape == image.shape


def test_cleaned_scan_keeps_its_size() -> None:
    png = page_png(realistic_scan_pdf(SCAN_LINES))
    assert Image.fromarray(clean_scan(png)).size == Image.open(io.BytesIO(png)).size


# ---- the engine ----------------------------------------------------------------------


def test_text_pages_keep_the_words_exactly(engine: DoclingEngine) -> None:
    other = ["9. Station diary", "(1) The officer in charge shall record every arrest."]
    pdf = text_pdf([TEXT_PAGE, other, TEXT_PAGE])
    pages = engine.text_pages(pdf, [1, 2, 3])
    assert [p.page_no for p in pages] == [1, 2, 3]
    assert all(p.source is Source.TEXT_LAYER and p.ocr_confidence is None for p in pages)
    text = all_text(pages[1])
    assert "9. Station diary" in text
    assert "The officer in charge shall record every arrest." in text
    assert "Powers of arrest" not in text  # blocks stay on their own page


def test_text_pages_can_skip_pages(engine: DoclingEngine) -> None:
    pdf = text_pdf([TEXT_PAGE, TEXT_PAGE, TEXT_PAGE])
    assert [p.page_no for p in engine.text_pages(pdf, [1, 3])] == [1, 3]


@pytest.mark.parametrize("angle", [0.0, 1.5])
def test_ocr_reads_a_scan_with_line_confidence(engine: DoclingEngine, angle: float) -> None:
    extraction = engine.ocr_page(
        7, page_png(realistic_scan_pdf(SCAN_LINES, angle=angle)), RENDER_DPI
    )
    assert extraction.page_no == 7
    assert extraction.source is Source.OCR
    assert "rapidocr" in extraction.engine
    assert extraction.ocr_confidence is not None
    assert extraction.ocr_confidence >= get_settings().ocr_confidence_min
    assert [line.text for line in extraction.lines] == SCAN_LINES
    assert all(0 <= line.confidence <= 1 for line in extraction.lines)


def test_blank_scan_scores_zero(engine: DoclingEngine) -> None:
    extraction = engine.ocr_page(1, page_png(realistic_scan_pdf([], blank=True)), RENDER_DPI)
    assert extraction.ocr_confidence == 0.0
    assert extraction.lines == []


# ---- the job step --------------------------------------------------------------------


async def extract_job(
    gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage, engine: DoclingEngine, pdf: bytes
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    reg = await upload(gps, curator, storage, pdf)
    await run_page_split(storage, reg.job_id)
    return reg.job_id, reg.document_id, reg.version_id


async def test_extraction_step_stores_pages_and_moves_on(
    owner: asyncpg.Connection,
    gps: uuid.UUID,
    curator: uuid.UUID,
    storage: LocalStorage,
    engine: DoclingEngine,
) -> None:
    pdf = merge_pdfs(text_pdf([TEXT_PAGE]), realistic_scan_pdf(SCAN_LINES))
    job_id, document_id, version_id = await extract_job(gps, curator, storage, engine, pdf)
    result = await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)
    assert (result.pages, result.text_pages, result.ocr_pages) == (2, 1, 1)
    assert (result.flagged_pages, result.newly_extracted) == (0, 2)
    assert (result.check_findings, result.review_pages) == (0, 0)
    for page_no, source in ((1, Source.TEXT_LAYER), (2, Source.OCR)):
        stored = PageExtraction.model_validate_json(
            await storage.get(extraction_key(gps, document_id, version_id, page_no))
        )
        assert stored.source is source
    job = await job_row(owner, gps, job_id)
    assert job["status"] == "chunking"
    assert json.loads(job["step_log"])[-1]["step"] == "extract"
    async with owner.transaction():
        await owner.execute("SELECT set_config('app.tenant_id', $1, true)", str(gps))
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        rows = await owner.fetch(
            "SELECT page_no, ocr_engine, ocr_confidence FROM content.page "
            "WHERE version_id = $1 ORDER BY page_no",
            version_id,
        )
    assert rows[0]["ocr_engine"].startswith("docling ") and rows[0]["ocr_confidence"] is None
    assert "rapidocr" in rows[1]["ocr_engine"] and rows[1]["ocr_confidence"] >= 0.9
    # The step does not run twice on a finished job.
    with pytest.raises(JobStateError, match="status chunking"):
        await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)


async def test_low_confidence_page_sends_job_to_review(
    owner: asyncpg.Connection,
    gps: uuid.UUID,
    curator: uuid.UUID,
    storage: LocalStorage,
    engine: DoclingEngine,
) -> None:
    pdf = merge_pdfs(text_pdf([TEXT_PAGE]), realistic_scan_pdf([], blank=True))
    job_id, _, _ = await extract_job(gps, curator, storage, engine, pdf)
    result = await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)
    assert (result.flagged_pages, result.review_pages) == (1, 1)
    job = await job_row(owner, gps, job_id)
    assert job["status"] == "needs_ocr_review"
    assert json.loads(job["step_log"])[-1]["flagged_pages"] == 1


async def test_targeted_checks_flag_pages_and_store_their_report(
    owner: asyncpg.Connection,
    gps: uuid.UUID,
    curator: uuid.UUID,
    storage: LocalStorage,
    engine: DoclingEngine,
) -> None:
    pdf = text_pdf([TEXT_PAGE, ["3. Bail", "(1) A person arrested may be granted bail."]])
    job_id, document_id, version_id = await extract_job(gps, curator, storage, engine, pdf)
    result = await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)
    assert (result.flagged_pages, result.check_findings) == (0, 1)
    assert (result.check_pages, result.review_pages) == (1, 1)
    report = CheckReport.model_validate_json(
        await storage.get(checks_key(gps, document_id, version_id))
    )
    [finding] = report.findings
    assert (finding.check, finding.page_no, finding.found, finding.expected) == (
        Check.NUMBERING_GAP,
        2,
        "3.",
        "2.",
    )
    job = await job_row(owner, gps, job_id)
    assert job["status"] == "needs_ocr_review"
    log = json.loads(job["step_log"])
    checks = next(entry for entry in log if entry["step"] == "checks")
    assert checks["flagged_pages"] == [2]
    assert checks["by_check"] == {"numbering_gap": 1}
    assert log[-1]["review_pages"] == [2]
    # The log holds counts and page numbers only, never document text.
    assert "Bail" not in job["step_log"]


async def test_interrupted_extraction_resumes(
    owner: asyncpg.Connection,
    gps: uuid.UUID,
    curator: uuid.UUID,
    storage: LocalStorage,
    engine: DoclingEngine,
) -> None:
    pdf = text_pdf([TEXT_PAGE, TEXT_PAGE])
    job_id, _, version_id = await extract_job(gps, curator, storage, engine, pdf)
    await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)
    # As if the worker stopped after page 1: page 2 unmarked, job still extracting.
    async with owner.transaction():
        await owner.execute("SELECT set_config('app.tenant_id', $1, true)", str(gps))
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        await owner.execute(
            "UPDATE content.page SET ocr_engine = NULL WHERE version_id = $1 AND page_no = 2",
            version_id,
        )
        await owner.execute(
            "UPDATE content.ingestion_job SET status = 'extracting' WHERE id = $1", job_id
        )
    result = await run_extraction(storage, job_id, engine=engine, ocr_confidence_min=0.9)
    assert result.newly_extracted == 1


async def test_extraction_needs_page_split_first(
    gps: uuid.UUID, curator: uuid.UUID, storage: LocalStorage, engine: DoclingEngine
) -> None:
    reg = await upload(gps, curator, storage, text_pdf([TEXT_PAGE]))
    with pytest.raises(JobStateError, match="status queued"):
        await run_extraction(storage, reg.job_id, engine=engine, ocr_confidence_min=0.9)


def test_model_weights_are_local(engine: DoclingEngine) -> None:
    root = Path(get_settings().docling_artifacts_path)
    assert (root / "RapidOcr" / "PP-OCRv6_rec_small.pth").is_file()
    assert (root / "docling-project--docling-layout-heron" / "model.safetensors").is_file()
