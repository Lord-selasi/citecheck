"""Docling extraction (SPEC §6 steps 4-5). Worker only: the api image has no Docling.

- Text-layer pages: Docling's layout-aware extraction of the PDF's own text; no OCR.
- Scanned pages: our cleaned page image (preprocess.py) through Docling's built-in OCR
  (RapidOCR, PyTorch backend, CPU), full page, with one confidence per text line.

Models load from the weights baked into the image (`docling_artifacts_path`); remote
services stay disabled, so no page content leaves the worker.
"""

import io
import math
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import Final

from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
from docling.datamodel.document import ConversionResult
from docling.datamodel.pipeline_options import OcrMode, PdfPipelineOptions, RapidOcrOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc.base import BoundingBox
from docling_core.types.doc.items.node import DocItem
from docling_core.types.doc.items.table.table import TableItem
from docling_core.types.doc.items.text import ListItem, SectionHeaderItem

from app.ingest.extraction import (
    Block,
    Box,
    ExtractionFailedError,
    Line,
    PageExtraction,
    Source,
)
from app.ingest.preprocess import scan_to_pdf

OCR_BACKEND: Final = "torch"


def _box(bbox: BoundingBox, page_height: float) -> Box:
    top_left = bbox.to_top_left_origin(page_height=page_height)
    return (top_left.l, top_left.t, top_left.r, top_left.b)


MAX_RUN_PAGES: Final = 25  # bounds memory per conversion on long documents


def _runs(page_nos: list[int], max_pages: int = MAX_RUN_PAGES) -> Iterator[tuple[int, int]]:
    """Contiguous (first, last) runs of at most `max_pages`, so Docling converts page
    ranges rather than single pages."""
    ordered = sorted(set(page_nos))
    start = previous = ordered[0]
    for page_no in ordered[1:]:
        if page_no != previous + 1 or page_no - start >= max_pages:
            yield start, previous
            start = page_no
        previous = page_no
    yield start, previous


class DoclingEngine:
    def __init__(self, artifacts_path: str | Path) -> None:
        artifacts = Path(artifacts_path)
        self.engine_name = f"docling {version('docling')}"
        self.ocr_engine_name = f"{self.engine_name} / rapidocr {OCR_BACKEND}"
        text_options = PdfPipelineOptions(
            artifacts_path=artifacts, do_ocr=False, enable_remote_services=False
        )
        ocr_options = PdfPipelineOptions(
            artifacts_path=artifacts,
            do_ocr=True,
            ocr_options=RapidOcrOptions(mode=OcrMode.FULL_PAGE, backend=OCR_BACKEND),
            generate_parsed_pages=True,  # keeps the OCR text lines and their confidences
            enable_remote_services=False,
        )
        self._text = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=text_options)}
        )
        self._ocr = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=ocr_options)}
        )

    def _convert(
        self, converter: DocumentConverter, pdf: bytes, first: int, last: int
    ) -> ConversionResult:
        result = converter.convert(
            DocumentStream(name="page.pdf", stream=io.BytesIO(pdf)),
            page_range=(first, last),
            raises_on_error=False,
        )
        if result.status is not ConversionStatus.SUCCESS:
            raise ExtractionFailedError("docling could not convert the page(s)")
        return result

    @staticmethod
    def _blocks(result: ConversionResult) -> dict[int, list[Block]]:
        document = result.document
        blocks: dict[int, list[Block]] = {}
        for item, _level in document.iterate_items():
            if not isinstance(item, DocItem) or not item.prov:
                continue
            prov = item.prov[0]
            page = document.pages[prov.page_no]
            rows: list[list[str]] | None = None
            text = getattr(item, "text", "")
            if isinstance(item, TableItem):
                rows = [[cell.text for cell in row] for row in item.data.grid]
                text = "\n".join(" | ".join(row) for row in rows)
            if not text and rows is None:
                continue  # pictures and other elements without text
            blocks.setdefault(prov.page_no, []).append(
                Block(
                    label=item.label.value,
                    text=text,
                    marker=(item.marker or None) if isinstance(item, ListItem) else None,
                    level=item.level if isinstance(item, SectionHeaderItem) else None,
                    rows=rows,
                    bbox=_box(prov.bbox, page.size.height),
                )
            )
        return blocks

    def text_pages(self, pdf: bytes, page_nos: list[int]) -> list[PageExtraction]:
        """Pages with a usable text layer, from the original PDF."""
        pages: list[PageExtraction] = []
        if not page_nos:
            return pages
        for first, last in _runs(page_nos):
            result = self._convert(self._text, pdf, first, last)
            blocks = self._blocks(result)
            for page_no in range(first, last + 1):
                size = result.document.pages[page_no].size
                pages.append(
                    PageExtraction(
                        page_no=page_no,
                        source=Source.TEXT_LAYER,
                        engine=self.engine_name,
                        ocr_confidence=None,
                        width=size.width,
                        height=size.height,
                        blocks=blocks.get(page_no, []),
                    )
                )
        return [p for p in pages if p.page_no in set(page_nos)]

    def ocr_page(self, page_no: int, png: bytes, dpi: int) -> PageExtraction:
        """One scanned page, from its rendered image, cleaned first."""
        result = self._convert(self._ocr, scan_to_pdf(png, dpi), 1, 1)
        size = result.document.pages[1].size
        parsed = result.pages[0].parsed_page
        lines: list[Line] = []
        if parsed is not None:
            for cell in parsed.textline_cells:
                if not cell.from_ocr or not cell.text.strip():
                    continue
                lines.append(
                    Line(
                        text=cell.text,
                        confidence=min(1.0, max(0.0, float(cell.confidence))),
                        bbox=_box(cell.rect.to_bounding_box(), size.height),
                    )
                )
        score = result.confidence.pages[1].ocr_score
        # No recognised text at all (blank or unreadable page) scores 0: it is flagged.
        confidence = 0.0 if not lines or math.isnan(score) else min(1.0, max(0.0, score))
        return PageExtraction(
            page_no=page_no,
            source=Source.OCR,
            engine=self.ocr_engine_name,
            ocr_confidence=confidence,
            width=size.width,
            height=size.height,
            blocks=self._blocks(result).get(1, []),
            lines=lines,
        )
