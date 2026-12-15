"""`make ingest` (BUILD_PLAN M1.11): one PDF, or a folder of PDFs with a metadata.csv.

    make ingest DOC=<pdf> META=<metadata.json> UPLOADER=<service number>
    make ingest SOURCES=<folder with metadata.csv> UPLOADER=<service number>

Runs the same registration and job steps as the worker, in the configured
tenant. The uploader must be an active user holding documents.upload; the database still
enforces every rule (uploaded_by = acting user, audience, audit). Prints counts only:
never document text, never exception messages (owner decision 2).
"""

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import SystemJob, TenantContext, dispose_engine, system_session, tenant_session
from app.ingest.bulk import MANIFEST_NAME, read_manifest, unit_index
from app.ingest.collections import CollectionError, collection_index
from app.ingest.extraction import ExtractionFailedError
from app.ingest.job import (
    JobStateError,
    docling_engine,
    job_status,
    run_extraction,
    run_page_split,
)
from app.ingest.register import (
    DocumentMetadata,
    MetadataConflictError,
    ShortTitleTakenError,
    UploadNotAllowedError,
    register_upload,
)
from app.ingest.scan import PdfRejectedError
from app.storage import build_storage
from app.storage.base import ObjectStorage

EXIT_REJECTED = 2
EXIT_NOT_ALLOWED = 3
EXIT_JOB_FAILED = 4
EXIT_SOME_FAILED = 5


async def _uploader(service_number: str) -> tuple[uuid.UUID, uuid.UUID | None]:
    async with system_session(SystemJob.INGESTION) as session:
        row = (
            await session.execute(
                text(
                    "SELECT app.current_tenant(), (SELECT id FROM identity.app_user "
                    "WHERE service_number = :sn AND status = 'active')"
                ),
                {"sn": service_number},
            )
        ).one()
    return row[0], row[1]


async def _ingest_one(
    storage: ObjectStorage,
    ctx: TenantContext,
    metadata: DocumentMetadata,
    data: bytes,
    prefix: str = "",
) -> int:
    """Register one PDF and split its pages; prints counts and ids, returns an exit code."""
    uploader_id = ctx.user_id
    if uploader_id is None:
        raise ValueError("ingestion needs an uploader")
    try:
        async with tenant_session(ctx) as session:
            reg = await register_upload(
                session, storage, uploader_id=uploader_id, metadata=metadata, data=data
            )
        print(
            f"{prefix}{'already registered' if reg.duplicate else 'registered'}: "
            f"document {reg.document_id} version {reg.version_id} job {reg.job_id} "
            f"({reg.page_count} pages, sha256 {reg.sha256[:12]}…)"
        )
        status = await job_status(reg.job_id)
        if status in ("queued", "scanning", "extracting"):
            split = await run_page_split(storage, reg.job_id)
            print(
                f"{prefix}page split: {split.pages} pages ({split.text_pages} with text layer, "
                f"{split.scanned_pages} need OCR), {split.newly_stored} newly stored"
            )
            settings = get_settings()
            engine = await asyncio.to_thread(docling_engine, settings.docling_artifacts_path)
            extracted = await run_extraction(
                storage,
                reg.job_id,
                engine=engine,
                ocr_confidence_min=settings.ocr_confidence_min,
            )
            print(
                f"{prefix}extraction: {extracted.text_pages} text pages, "
                f"{extracted.ocr_pages} OCR pages, {extracted.flagged_pages} below "
                f"{settings.ocr_confidence_min:.2f} confidence, "
                f"{extracted.newly_extracted} newly extracted"
            )
            print(
                f"{prefix}targeted checks: {extracted.check_findings} findings on "
                f"{extracted.check_pages} pages; {extracted.review_pages} pages need "
                "curator sign-off"
            )
            status = await job_status(reg.job_id)
        print(f"{prefix}job status: {status}")
        return 0
    except PdfRejectedError as exc:
        print(f"{prefix}rejected: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    except UploadNotAllowedError:
        print(f"{prefix}uploader: not allowed to upload documents", file=sys.stderr)
        return EXIT_NOT_ALLOWED
    except (CollectionError, MetadataConflictError, ShortTitleTakenError) as exc:
        # Both carry fixed wording only.
        print(f"{prefix}metadata: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    except JobStateError as exc:
        # JobStateError text is our own fixed wording (status or failure code).
        print(f"{prefix}job: {exc}", file=sys.stderr)
        return EXIT_JOB_FAILED
    except ExtractionFailedError:
        print(f"{prefix}job: extraction failed", file=sys.stderr)
        return EXIT_JOB_FAILED


async def _context(service_number: str) -> TenantContext | None:
    tenant_id, uploader_id = await _uploader(service_number)
    if uploader_id is None:
        print("uploader: no active user with that service number", file=sys.stderr)
        return None
    return TenantContext(tenant_id=tenant_id, user_id=uploader_id)


async def run(doc: Path, meta: Path, service_number: str) -> int:
    """One PDF with a metadata JSON file."""
    try:
        metadata = DocumentMetadata.model_validate_json(await asyncio.to_thread(meta.read_bytes))
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            field = ".".join(str(p) for p in error["loc"]) or "(metadata)"
            print(f"metadata: {field}: {error['msg']}", file=sys.stderr)
        return EXIT_REJECTED
    data = await asyncio.to_thread(doc.read_bytes)
    try:
        ctx = await _context(service_number)
        if ctx is None:
            return EXIT_NOT_ALLOWED
        return await _ingest_one(build_storage(get_settings()), ctx, metadata, data)
    finally:
        await dispose_engine()


async def run_bulk(sources: Path, service_number: str) -> int:
    """Every PDF listed in <sources>/metadata.csv. Nothing is ingested if any row is wrong."""
    manifest = sources / MANIFEST_NAME
    if not await asyncio.to_thread(manifest.is_file):
        print(f"bulk: {MANIFEST_NAME} not found in the sources folder", file=sys.stderr)
        return EXIT_REJECTED
    raw = await asyncio.to_thread(manifest.read_bytes)
    try:
        ctx = await _context(service_number)
        if ctx is None:
            return EXIT_NOT_ALLOWED
        async with tenant_session(ctx) as session:
            units = unit_index(
                [
                    (r[0], r[1])
                    for r in await session.execute(text("SELECT id, name FROM identity.unit"))
                ]
            )
            collections = await collection_index(session)
        rows, errors = await asyncio.to_thread(read_manifest, sources, raw, units, collections)
        for error in errors:
            print(str(error), file=sys.stderr)
        if errors:
            print(
                f"bulk: {len(errors)} problem(s); "
                "nothing was ingested; fix the errors above and run again.",
                file=sys.stderr,
            )
            return EXIT_REJECTED
        storage = build_storage(get_settings())
        failed = 0
        for row in rows:
            data = await asyncio.to_thread(row.path.read_bytes)
            prefix = f"line {row.line} ({row.metadata.short_title}): "
            if await _ingest_one(storage, ctx, row.metadata, data, prefix) != 0:
                failed += 1
        print(f"bulk: {len(rows) - failed} of {len(rows)} ingested, {failed} failed")
        return EXIT_SOME_FAILED if failed else 0
    finally:
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--doc", type=Path, help="one PDF (with --meta)")
    parser.add_argument("--meta", type=Path, help="metadata JSON for --doc")
    parser.add_argument("--sources", type=Path, help="folder with PDFs and metadata.csv")
    parser.add_argument("--uploader", required=True, help="service number of the uploader")
    args = parser.parse_args()
    if args.sources is not None and args.doc is None and args.meta is None:
        return asyncio.run(run_bulk(args.sources, args.uploader))
    if args.sources is None and args.doc is not None and args.meta is not None:
        return asyncio.run(run(args.doc, args.meta, args.uploader))
    parser.error("give either --doc and --meta, or --sources")


if __name__ == "__main__":
    sys.exit(main())
