"""BUILD_PLAN M1.11: `make ingest` runs registration and page split for one PDF."""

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

pytestmark = pytest.mark.integration

SECRET_LINE = "(1) The officer in charge shall record the arrest in the station diary."


@pytest.fixture
async def service_number(owner: asyncpg.Connection) -> str:
    gps: uuid.UUID = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    user = await active_user(owner, gps)
    await grant(owner, gps, user, ["documents.upload"])
    return "U" + user.hex[-12:]  # active_user's service number


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    storage = LocalStorage(tmp_path / "storage", b"k" * 32)
    monkeypatch.setattr(ingest, "build_storage", lambda _settings: storage)
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(text_pdf([["9. Station diary", SECRET_LINE]]))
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
    assert await ingest.run(doc, meta, service_number) == 0
    again = capsys.readouterr()
    assert "already registered" in again.out
    assert "0 newly stored" in again.out
    assert "station diary" not in (again.out + again.err).lower()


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
