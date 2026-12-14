"""SPEC §6 steps 2-3; M1 acceptance: malformed, encrypted and non-PDF files are rejected."""

import hashlib

import pytest

from app.ingest import scan
from app.ingest.pages import has_text_layer, page_texts, render_pages, system_words
from app.ingest.scan import PdfRejectedError, RejectReason, scan_pdf
from tests.ingest.pdfs import scanned_pdf, text_pdf

CLAUSE = [
    "12. Rights of a person arrested",
    "(1) A person who is arrested shall be informed immediately of the reasons",
    "for the arrest and of the right to a lawyer of the choice of that person.",
]
WORDS = frozenset(
    [
        "a",
        "person",
        "who",
        "is",
        "arrested",
        "shall",
        "be",
        "informed",
        "immediately",
        "of",
        "the",
        "reasons",
        "for",
        "arrest",
        "and",
        "right",
        "to",
        "lawyer",
        "choice",
        "that",
        "rights",
    ]
)


def test_valid_pdf_is_accepted() -> None:
    data = text_pdf([CLAUSE, CLAUSE])
    result = scan_pdf(data)
    assert result.page_count == 2
    assert result.sha256 == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"PK\x03\x04 a zip file", RejectReason.NOT_PDF),
        (b"<html>%PDF-1.4</html>", RejectReason.NOT_PDF),
        (b"", RejectReason.NOT_PDF),
        (b"%PDF-1.4\nthis is not really a pdf\n%%EOF", RejectReason.MALFORMED),
        (text_pdf([CLAUSE])[:200], RejectReason.MALFORMED),
        (text_pdf([CLAUSE], encrypt=True), RejectReason.ENCRYPTED),
    ],
    ids=["zip", "html", "empty-file", "garbage", "truncated", "encrypted"],
)
def test_bad_files_are_rejected_with_a_clear_reason(data: bytes, reason: RejectReason) -> None:
    with pytest.raises(PdfRejectedError) as caught:
        scan_pdf(data)
    assert caught.value.reason is reason
    assert str(caught.value) == scan.REJECT_MESSAGES[reason]


def test_oversized_file_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    data = text_pdf([CLAUSE])
    monkeypatch.setattr(scan, "MAX_PDF_BYTES", len(data) - 1)
    with pytest.raises(PdfRejectedError) as caught:
        scan_pdf(data)
    assert caught.value.reason is RejectReason.TOO_LARGE


def test_text_page_has_text_layer_and_scan_does_not() -> None:
    [text_page] = page_texts(text_pdf([CLAUSE]), WORDS)
    [image_page] = page_texts(scanned_pdf(CLAUSE), WORDS)
    assert text_page.has_text_layer
    assert "shall be informed immediately" in text_page.text
    assert not image_page.has_text_layer


def test_garbage_text_layer_is_not_usable() -> None:
    garbage = "xq7 Zkkq brrtl vvnm qqwe rtyu Pplk mnbv zxcv lkjh gfds poiu ytre wqas"
    usable, ratio = has_text_layer(garbage, WORDS)
    assert not usable
    assert ratio < 0.6


def test_short_text_is_not_a_text_layer() -> None:
    usable, _ = has_text_layer("A person arrested", WORDS)
    assert not usable


def test_system_dictionary_is_installed() -> None:
    words = system_words()
    assert {"arrest", "person", "informed", "lawyer"} <= words


def test_pages_render_to_png_at_200_dpi() -> None:
    pages = list(render_pages(text_pdf([CLAUSE, CLAUSE])))
    assert [p.page_no for p in pages] == [1, 2]
    png = pages[0].png
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width = int.from_bytes(png[16:20], "big")
    assert width == round(595 * 200 / 72)


def test_rejection_wording_is_the_approved_text() -> None:
    """Owner-approved wording (2026-12-13), also in UX.md §6.3. Change both together."""
    assert scan.REJECT_MESSAGES == {
        RejectReason.NOT_PDF: "This file is not a PDF. Upload a PDF.",
        RejectReason.TOO_LARGE: (
            "This file is larger than 200 MB. Split or compress it, then upload again."
        ),
        RejectReason.ENCRYPTED: (
            "This PDF is encrypted or password-protected. Upload an unprotected copy."
        ),
        RejectReason.MALFORMED: (
            "This PDF is damaged and cannot be read. Re-save or re-scan it, then upload again."
        ),
        RejectReason.EMPTY: "This PDF has no pages.",
    }
