"""SPEC §6 step 3: render each page to PNG and decide whether it has a usable text layer."""

import io
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final

import pypdfium2 as pdfium

RENDER_DPI: Final = 200
MIN_TEXT_CHARS: Final = 50
MIN_DICTIONARY_RATIO: Final = 0.6
# Installed by the `wamerican` Debian package in the backend image.
SYSTEM_WORDS: Final = Path("/usr/share/dict/words")

_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")


@lru_cache(maxsize=1)
def system_words() -> frozenset[str]:
    return frozenset(
        line.strip().lower() for line in SYSTEM_WORDS.read_text().splitlines() if line.strip()
    )


@dataclass(frozen=True, slots=True)
class PageText:
    page_no: int  # 1-based
    text: str
    has_text_layer: bool
    dictionary_ratio: float


@dataclass(frozen=True, slots=True)
class RenderedPage:
    page_no: int
    png: bytes


def dictionary_ratio(text: str, words: frozenset[str]) -> float:
    tokens = _WORD_RE.findall(text)
    if not tokens:
        return 0.0
    known = sum(1 for t in tokens if t.lower() in words)
    return known / len(tokens)


def has_text_layer(text: str, words: frozenset[str]) -> tuple[bool, float]:
    """≥ 50 non-space characters and ≥ 60% dictionary words (garbage OCR layers fail)."""
    ratio = dictionary_ratio(text, words)
    chars = sum(1 for c in text if not c.isspace())
    return chars >= MIN_TEXT_CHARS and ratio >= MIN_DICTIONARY_RATIO, ratio


def page_texts(data: bytes, words: frozenset[str]) -> list[PageText]:
    pdf = pdfium.PdfDocument(data)
    try:
        result = []
        for index in range(len(pdf)):
            page = pdf[index]
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_range()
            finally:
                textpage.close()
                page.close()
            usable, ratio = has_text_layer(text, words)
            result.append(PageText(index + 1, text, usable, ratio))
        return result
    finally:
        pdf.close()


def render_pages(data: bytes, dpi: int = RENDER_DPI) -> Iterator[RenderedPage]:
    """One PNG per page, rendered without forms or annotations (nothing in the PDF runs)."""
    pdf = pdfium.PdfDocument(data)
    try:
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                bitmap = page.render(scale=dpi / 72, draw_annots=False)
                buffer = io.BytesIO()
                bitmap.to_pil().save(buffer, format="PNG", optimize=True)
            finally:
                page.close()
            yield RenderedPage(index + 1, buffer.getvalue())
    finally:
        pdf.close()
