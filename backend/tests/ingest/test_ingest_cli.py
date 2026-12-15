"""BUILD_PLAN M1.11: `make ingest` runs registration, page split and extraction."""

import json
import uuid
from pathlib import Path

import asyncpg
import pytest

from app.storage.local import LocalStorage
from scripts import ingest
from tests.conftest import active_user
from tests.ingest.pdfs import text_pdf
from tests.ingest.test_register import grant
from tests.world import ensure_collection

CLI_COLLECTION = "CLI tests"

pytestmark = pytest.mark.integration

SECRET_LINE = "(1) The officer in charge shall record the arrest in the station diary."


@pytest.fixture
async def service_number(owner: asyncpg.Connection) -> str:
    gps: uuid.UUID = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    user = await active_user(owner, gps)
    await grant(owner, gps, user, ["documents.upload"])
    await ensure_collection(owner, gps, CLI_COLLECTION)
    return "U" + user.hex[-12:]  # active_user's service number


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    storage = LocalStorage(tmp_path / "storage", b"k" * 32)
    monkeypatch.setattr(ingest, "build_storage", lambda _settings: storage)
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(text_pdf([["1. Station diary", SECRET_LINE]]))
    meta = tmp_path / "meta.json"
    meta.write_text(
        json.dumps(
            {
                "title": "Station Procedures",
                "short_title": f"SP {uuid.uuid4().hex[:8]}",
                "doc_type": "sop",
                "issuing_body": "Ghana Police Service",
                "edition_label": "2021",
                "edition_date": "2021-03-01",
                "collection": CLI_COLLECTION,
            }
        )
    )
    return doc, meta


async def test_ingest_registers_and_splits(
    service_number: str, files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, meta = files
    assert await ingest.run(doc, meta, service_number) == 0
    out = capsys.readouterr().out
    assert "registered: document" in out
    assert "page split: 1 pages (1 with text layer, 0 need OCR), 1 newly stored" in out
    assert "extraction: 1 text pages, 0 OCR pages, 0 below 0.90 confidence" in out
    assert "targeted checks: 0 findings on 0 pages; 0 pages need curator sign-off" in out
    assert "job status: chunking" in out
    assert await ingest.run(doc, meta, service_number) == 0
    again = capsys.readouterr()
    assert "already registered" in again.out
    assert "page split" not in again.out  # nothing left to redo
    assert "job status: chunking" in again.out
    assert "station diary" not in (again.out + again.err).lower()


async def test_ingest_reports_targeted_check_findings(
    service_number: str, files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, meta = files
    doc.write_bytes(text_pdf([["1. Station diary", SECRET_LINE], ["3. Cells", SECRET_LINE]]))
    assert await ingest.run(doc, meta, service_number) == 0
    out = capsys.readouterr().out
    assert "targeted checks: 1 findings on 1 pages; 1 pages need curator sign-off" in out
    assert "job status: needs_ocr_review" in out
    assert "cells" not in out.lower()


async def test_ingest_rejects_encrypted_pdf(
    service_number: str, files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, meta = files
    doc.write_bytes(text_pdf([[SECRET_LINE]], encrypt=True))
    assert await ingest.run(doc, meta, service_number) == ingest.EXIT_REJECTED
    assert "encrypted" in capsys.readouterr().err


async def test_ingest_reports_bad_metadata_without_values(
    service_number: str, files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, meta = files
    meta.write_text(json.dumps({"title": "x", "doc_type": "SECRET-VALUE"}))
    assert await ingest.run(doc, meta, service_number) == ingest.EXIT_REJECTED
    err = capsys.readouterr().err
    assert "metadata: doc_type:" in err
    assert "metadata: short_title:" in err
    assert "SECRET-VALUE" not in err


async def test_ingest_unknown_uploader(
    files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, meta = files
    assert await ingest.run(doc, meta, "NOBODY") == ingest.EXIT_NOT_ALLOWED
    assert "no active user" in capsys.readouterr().err


# ---- bulk: a folder of PDFs with metadata.csv (owner, 2026-12-13) ---------------------

CSV_HEADER = "file,title,short_title,doc_type,issuing_body,edition_label,edition_date,collection\n"


def csv_row(file: str, short_title: str) -> str:
    return (
        f"{file},Station Procedures,{short_title},sop,Ghana Police Service,2021,2021-03-01,"
        f"{CLI_COLLECTION}\n"
    )


@pytest.fixture
def sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    storage = LocalStorage(tmp_path / "storage", b"k" * 32)
    monkeypatch.setattr(ingest, "build_storage", lambda _settings: storage)
    folder = tmp_path / "sources"
    folder.mkdir()
    (folder / "a.pdf").write_bytes(text_pdf([["1. Diary", SECRET_LINE]]))
    (folder / "b.pdf").write_bytes(text_pdf([["2. Cells", SECRET_LINE], [SECRET_LINE]]))
    return folder


async def test_bulk_ingests_every_row(
    service_number: str, sources: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tag = uuid.uuid4().hex[:8]
    (sources / "metadata.csv").write_text(
        CSV_HEADER + csv_row("a.pdf", f"A {tag}") + csv_row("b.pdf", f"B {tag}")
    )
    assert await ingest.run_bulk(sources, service_number) == 0
    out = capsys.readouterr().out
    assert f"line 2 (A {tag}): registered: document" in out
    assert f"line 3 (B {tag}): page split: 2 pages" in out
    assert "bulk: 2 of 2 ingested, 0 failed" in out
    assert "diary" not in out.lower()


async def test_bulk_with_a_bad_row_ingests_nothing(
    owner: asyncpg.Connection,
    service_number: str,
    sources: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tag = uuid.uuid4().hex[:8]
    (sources / "metadata.csv").write_text(
        CSV_HEADER + csv_row("a.pdf", f"A {tag}") + csv_row("missing.pdf", f"B {tag}")
    )
    assert await ingest.run_bulk(sources, service_number) == ingest.EXIT_REJECTED
    err = capsys.readouterr().err
    assert "metadata.csv line 3: file: no such file" in err
    assert "nothing was ingested; fix the errors above and run again." in err
    gps = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    async with owner.transaction():
        await owner.execute("SELECT set_config('app.tenant_id', $1, true)", str(gps))
        await owner.execute("SELECT set_config('app.system_job', 'ingestion', true)")
        found = await owner.fetchval(
            "SELECT count(*) FROM content.document WHERE short_title = $1", f"A {tag}"
        )
    assert found == 0


async def test_bulk_reports_a_rejected_file_and_carries_on(
    service_number: str, sources: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tag = uuid.uuid4().hex[:8]
    (sources / "a.pdf").write_bytes(text_pdf([[SECRET_LINE]], encrypt=True))
    (sources / "metadata.csv").write_text(
        CSV_HEADER + csv_row("a.pdf", f"A {tag}") + csv_row("b.pdf", f"B {tag}")
    )
    assert await ingest.run_bulk(sources, service_number) == ingest.EXIT_SOME_FAILED
    captured = capsys.readouterr()
    assert f"line 2 (A {tag}): rejected: This PDF is encrypted" in captured.err
    assert "bulk: 1 of 2 ingested, 1 failed" in captured.out


async def test_bulk_without_manifest(
    service_number: str, sources: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await ingest.run_bulk(sources, service_number) == ingest.EXIT_REJECTED
    assert "metadata.csv not found" in capsys.readouterr().err
