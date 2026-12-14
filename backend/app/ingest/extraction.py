"""What extraction produces for one page (SPEC §6 steps 4-5), stored as JSON in storage.

One object per page, next to the page image: `extracted/{tenant}/{document}/{version}/
{page:04d}.json`. Our own format rather than Docling's, so later steps (targeted checks,
review screen, cleaning, chunking) do not depend on Docling internals, and a single page can
be replaced on its own (a curator's Textract re-run). Readers reach it only through
endpoints that first read the version row under RLS, as with page images and originals.

Text is stored exactly as extracted. Nothing here repairs or rewords it.
"""

import enum
import uuid
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

EXTRACTION_FORMAT: Final = 1

Score = Annotated[float, Field(ge=0, le=1)]
Box = tuple[float, float, float, float]  # left, top, right, bottom; points, top-left origin


class ExtractionFailedError(RuntimeError):
    """Docling could not convert a page or run (fixed wording; never Docling's text)."""


class Source(enum.StrEnum):
    TEXT_LAYER = "text_layer"
    OCR = "ocr"
    TEXTRACT = "textract"


class Block(BaseModel):
    """A layout element in reading order: heading, paragraph, list item, table, ..."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str  # Docling's label, e.g. section_header, text, list_item, table, page_header
    text: str
    marker: str | None = None  # list marker Docling split off the text, e.g. "(1)"
    level: int | None = None  # heading level, when known
    rows: list[list[str]] | None = None  # table cells, row by row
    bbox: Box | None = None


class Line(BaseModel):
    """One OCR text line with the engine's confidence (Docling reports lines, not words)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    confidence: Score
    bbox: Box


class PageExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: int = EXTRACTION_FORMAT
    page_no: int = Field(ge=1)
    source: Source
    engine: str  # e.g. "docling 2.151.1 / rapidocr torch"
    # Mean OCR line confidence; None for text-layer pages (nothing was recognised).
    ocr_confidence: Score | None
    width: float = Field(gt=0)
    height: float = Field(gt=0)
    blocks: list[Block]
    lines: list[Line] = Field(default_factory=list)


def extraction_key(
    tenant_id: uuid.UUID, document_id: uuid.UUID, version_id: uuid.UUID, page_no: int
) -> str:
    return f"extracted/{tenant_id}/{document_id}/{version_id}/{page_no:04d}.json"
