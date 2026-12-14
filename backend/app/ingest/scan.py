"""SPEC §6 step 2: decide whether an uploaded file is a PDF we are willing to process.

The file is only ever opened by pdfium for reading; pdfium is used without a form
environment, so PDF JavaScript never runs. Later steps re-render pages to images and read
the text layer, which drops embedded files, annotations and scripts.
"""

import enum
import hashlib
from dataclasses import dataclass
from typing import Final

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

MAX_PDF_BYTES: Final = 200 * 1024 * 1024
PDF_MAGIC: Final = b"%PDF-"


class RejectReason(enum.StrEnum):
    NOT_PDF = "not_pdf"
    TOO_LARGE = "too_large"
    ENCRYPTED = "encrypted"
    MALFORMED = "malformed"
    EMPTY = "empty"


# Shown to the curator (admin screens and `make ingest`). Wording approved by the owner
# 2026-12-13; UX.md §6.3 holds the same text.
REJECT_MESSAGES: Final = {
    RejectReason.NOT_PDF: "This file is not a PDF. Upload a PDF.",
    RejectReason.TOO_LARGE: "This file is larger than 200 MB. Split or compress it, then "
    "upload again.",
    RejectReason.ENCRYPTED: "This PDF is encrypted or password-protected. Upload an "
    "unprotected copy.",
    RejectReason.MALFORMED: "This PDF is damaged and cannot be read. Re-save or re-scan it, "
    "then upload again.",
    RejectReason.EMPTY: "This PDF has no pages.",
}


class PdfRejectedError(ValueError):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(REJECT_MESSAGES[reason])
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ScannedPdf:
    sha256: str
    page_count: int
    size_bytes: int


def scan_pdf(data: bytes) -> ScannedPdf:
    """Reject anything that is not a readable, unencrypted PDF with at least one page."""
    if len(data) > MAX_PDF_BYTES:
        raise PdfRejectedError(RejectReason.TOO_LARGE)
    if not data.startswith(PDF_MAGIC):
        raise PdfRejectedError(RejectReason.NOT_PDF)
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        if getattr(exc, "err_code", None) == pdfium_c.FPDF_ERR_PASSWORD:
            raise PdfRejectedError(RejectReason.ENCRYPTED) from exc
        raise PdfRejectedError(RejectReason.MALFORMED) from exc
    try:
        # An empty user password opens without error, so check for any security handler.
        if pdfium_c.FPDF_GetSecurityHandlerRevision(pdf.raw) != -1:
            raise PdfRejectedError(RejectReason.ENCRYPTED)
        page_count = len(pdf)
    finally:
        pdf.close()
    if page_count == 0:
        raise PdfRejectedError(RejectReason.EMPTY)
    return ScannedPdf(
        sha256=hashlib.sha256(data).hexdigest(), page_count=page_count, size_bytes=len(data)
    )
