"""SPEC §6 step 6: targeted checks over a version's extracted pages. Flag, never fix.

Three checks, each producing findings that point at a page (and a block or OCR line on it)
so the review screen can highlight the span:

- numbering: clause numbers that skip or repeat. Four levels are followed, each restarting
  under its parent: sections ("12."), subsections ("(3)"), paragraphs ("(b)") and
  subparagraphs ("(iv)"). A number 1 / (1) / (a) / (i) starts a new run without a flag:
  contents pages, schedules and parts all restart numbering, and a missing parent number
  is already caught at the parent's level.
- low-confidence numbers: on OCR pages, a number or time expression
  (`\\d+\\s*(hours?|days?|months?|years?)`) on a line whose confidence is below the
  threshold. Docling reports confidence per line, not per character (SPEC §6 step 5), so
  the line's score stands for each of its characters. Separately, a time expression whose
  number has letters OCR often reads for digits ("l2 hours", "4O days") is flagged at any
  confidence.
- headings: a heading that names a Part, Chapter or Schedule without a number we can
  read, or that starts with something like a clause number that is not one ("l2.").

The checks see text exactly as extracted, so a typo in the publisher's own text layer is
flagged as well; the curator explains it at sign-off.
"""

import enum
import re
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from app.ingest.extraction import Block, PageExtraction, Source

CHECKS_FORMAT: Final = 1

# Layout labels that are never body text: running heads, footers, page furniture.
_SKIPPED_LABELS: Final = frozenset(
    {"page_header", "page_footer", "footnote", "picture", "table", "caption", "formula"}
)


class Check(enum.StrEnum):
    NUMBERING_GAP = "numbering_gap"
    NUMBERING_REPEAT = "numbering_repeat"
    LOW_CONFIDENCE_NUMBER = "low_confidence_number"
    SUSPECT_DIGITS = "suspect_digits"
    HEADING_UNPARSED = "heading_unparsed"


class Level(enum.StrEnum):
    SECTION = "section"
    SUBSECTION = "subsection"
    PARAGRAPH = "paragraph"
    SUBPARAGRAPH = "subparagraph"
    DECIMAL = "decimal"  # "6.1.", "23.3.1.": each number continues the one above it


class Finding(BaseModel):
    """One flagged span. `block` or `line` indexes into the page's extraction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check: Check
    page_no: int = Field(ge=1)
    block: int | None = None
    line: int | None = None
    start: int | None = None  # character offsets of the span within the block or line text
    end: int | None = None
    level: Level | None = None
    found: str | None = None  # the number as written, e.g. "14." or "(c)"
    expected: str | None = None  # the number the sequence called for, e.g. "13." or "(e)"
    confidence: float | None = None


class CheckReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: int = CHECKS_FORMAT
    confidence_min: float
    findings: list[Finding]

    @property
    def flagged_pages(self) -> list[int]:
        return sorted({f.page_no for f in self.findings})


# ---- numbers ---------------------------------------------------------------------------

_ROMAN: Final = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
_ROMAN_RE: Final = re.compile(r"^(c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$")


def roman_value(token: str) -> int | None:
    token = token.lower()
    if not token or not _ROMAN_RE.match(token):
        return None
    total = 0
    for i, ch in enumerate(token):
        value = _ROMAN[ch]
        total += -value if i + 1 < len(token) and _ROMAN[token[i + 1]] > value else value
    return total


def to_roman(value: int) -> str:
    out = []
    for amount, numeral in (
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    ):
        while value >= amount:
            out.append(numeral)
            value -= amount
    return "".join(out)


def letter_value(token: str) -> int | None:
    """(a)=1 ... (z)=26, then (aa)=27 ... the doubled form statutes use after (z)."""
    if len(token) == 1 and "a" <= token <= "z":
        return ord(token) - ord("a") + 1
    if len(token) == 2 and token[0] == token[1] and "a" <= token[0] <= "z":
        return 26 + ord(token[0]) - ord("a") + 1
    return None


def to_letter(value: int) -> str:
    if value <= 26:
        return chr(ord("a") + value - 1)
    return chr(ord("a") + value - 27) * 2


_UNITS: Final = {
    w: i
    for i, w in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
        ]
    )
}
_TENS: Final = {
    w: 10 * i
    for i, w in enumerate(
        ["_", "_", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
    )
    if w != "_"
}
_ORDINALS: Final = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
}


def word_number(token: str) -> int | None:
    """ONE ... NINETY-NINE and FIRST ... TWENTIETH, as headings spell them."""
    token = token.lower().strip()
    if token in _UNITS:
        return _UNITS[token]
    if token in _TENS:
        return _TENS[token]
    if token in _ORDINALS:
        return _ORDINALS[token]
    tens, sep, unit = token.partition("-")
    if sep and tens in _TENS and unit in _UNITS and 0 < _UNITS[unit] < 10:
        return _TENS[tens] + _UNITS[unit]
    if sep and tens in _TENS and unit in _ORDINALS and _ORDINALS[unit] < 10:
        return _TENS[tens] + _ORDINALS[unit]
    return None


# ---- headings --------------------------------------------------------------------------


class HeadingKind(enum.StrEnum):
    PART = "part"
    CHAPTER = "chapter"
    SCHEDULE = "schedule"
    SECTION = "section"  # "12. Detention"
    DECIMAL = "decimal"  # "19.1." or "23.3.1. Title"
    TITLE = "title"  # a heading with no number


@dataclass(frozen=True, slots=True)
class Heading:
    kind: HeadingKind
    number: int | None
    suffix: str  # "A" in "6A."
    title: str


_KEYWORD_HEADING: Final = re.compile(r"^\s*(PART|CHAPTER)\b\s*(?P<num>[\w-]+)?", re.IGNORECASE)
_SCHEDULE_FIRST: Final = re.compile(r"^\s*(?P<num>[\w-]+)\s+SCHEDULE\b", re.IGNORECASE)
_SCHEDULE_AFTER: Final = re.compile(r"^\s*SCHEDULE\b\s*(?P<num>[\w-]+)?", re.IGNORECASE)
_SECTION_HEADING: Final = re.compile(r"^\s*(?P<num>\d{1,3})(?P<suffix>[A-HJ-NP-Z]?)\.(?=\s|$)")
_DECIMAL_HEADING: Final = re.compile(r"^\s*(?P<num>\d{1,3}(?:\.\d{1,3}){1,3})\.?(?=\s|$)")
# Starts like a clause number but is not one: digits mixed with letters OCR confuses.
_BROKEN_NUMBER: Final = re.compile(r"^\s*(?=[\dOoIlSB]*\d)[\dOoIlSB]{1,4}[.,]\s")


def _heading_number(token: str | None) -> int | None:
    if not token:
        return None
    if token.isdigit():
        return int(token)
    return roman_value(token) or word_number(token)


def parse_heading(text: str) -> Heading | None:
    """The heading's kind and number, or None when it names a level but the number is
    unreadable, or opens with a broken clause number. Plain titles always parse."""
    stripped = text.strip()
    if not stripped:
        return None
    if match := _KEYWORD_HEADING.match(stripped):
        number = _heading_number(match["num"])
        if number is None:
            return None
        kind = HeadingKind(match[1].lower())
        return Heading(kind, number, "", stripped[match.end() :].strip(" .:-"))
    for pattern in (_SCHEDULE_FIRST, _SCHEDULE_AFTER):
        if match := pattern.match(stripped):
            token = match["num"]
            if token is None or token.lower() in {"to", "of", "the"}:
                # "SCHEDULE" alone, or "SCHEDULE TO THE ACT": one unnumbered schedule.
                return Heading(HeadingKind.SCHEDULE, None, "", stripped)
            number = _heading_number(token)
            if number is None:
                return None
            return Heading(HeadingKind.SCHEDULE, number, "", stripped)
    if match := _DECIMAL_HEADING.match(stripped):
        parts = match["num"].split(".")
        rest = stripped[match.end() :].strip()
        return Heading(HeadingKind.DECIMAL, int(parts[-1]), "", rest)
    if match := _SECTION_HEADING.match(stripped):
        rest = stripped[match.end() :].strip()
        return Heading(HeadingKind.SECTION, int(match["num"]), match["suffix"], rest)
    if _BROKEN_NUMBER.match(stripped):
        return None
    letters = sum(ch.isalpha() for ch in stripped)
    if letters < 0.5 * sum(not ch.isspace() for ch in stripped):
        return None  # mostly symbols and digits: a garbled line, not a title
    return Heading(HeadingKind.TITLE, None, "", stripped)


def _is_heading(block: Block) -> bool:
    if block.label in ("section_header", "title"):
        return True
    # Text-layer documents often carry headings as plain text (the Constitution does).
    return bool(re.match(r"^\s*(PART|CHAPTER)\b", block.text))


# ---- clause numbering ------------------------------------------------------------------

# Where a block opens: an amendment marker first ("1 [8." in a consolidated edition, where
# the 1 is the note number and the bracket opens the amended text), then the numbers.
_AMENDMENT_OPEN: Final = re.compile(r"(?:\d{1,2}\s+(?=\[))?\[?\s*")
# A section number at the start of a block: "12.", "6A.", "10.There". An inserted
# section's letter is never I or O, which OCR reads for 1 and 0 ("1O.").
_SECTION_START: Final = re.compile(
    r"(?P<num>\d{1,3})(?P<suffix>[A-HJ-NP-Z]?)\.(?=\s|\(|[A-Z]|$)\s*"
)
_BRACKET_START: Final = re.compile(r"\[?\((?P<tok>\d{1,3}|[a-z]{1,4})\)\s*")
# Inside a block a section number counts only when it continues the sequence ("108. Title
# 109. Title" on a contents page): years and amounts ("in 1992. The") look the same.
# The number may also end the block: web pages put "2." after the text of paragraph 1.
_SECTION_INLINE: Final = re.compile(
    r"(?<=[\s\]])\[?(?P<num>\d{1,3})(?P<suffix>[A-HJ-NP-Z]?)\.\s*(?=[A-Z(]|$)"
)
# Decimal numbering ("6.1.", "23.3.1."), at the start of a block or anywhere inside it; a
# decimal number with its trailing dot is not a cross-reference ("paragraph 5.9)").
_DECIMAL: Final = re.compile(r"(?<![\w.])(?P<num>\d{1,3}(?:\.\d{1,3}){1,3})\.(?=\s|$)")
_BRACKET_INLINE: Final = re.compile(r"\((?P<tok>\d{1,3}|[a-z]{1,4})\)")
# Words that make a bracketed number a cross-reference ("clause (1) of this article",
# "sub-regulations (2), (3) and (4)") rather than the start of a provision.
_REFERENCE_WORDS: Final = frozenset(
    [
        "article",
        "articles",
        "section",
        "sections",
        "subsection",
        "subsections",
        "sub-section",
        "sub-sections",
        "regulation",
        "regulations",
        "sub-regulation",
        "sub-regulations",
        "clause",
        "clauses",
        "paragraph",
        "paragraphs",
        "sub-paragraph",
        "sub-paragraphs",
        "subparagraph",
        "subparagraphs",
        "rule",
        "rules",
        "item",
        "items",
        "schedule",
        "and",
        "or",
        "to",
    ]
)
_PREVIOUS_WORD: Final = re.compile(r"([A-Za-z-]+)\s*$")
# An amendment note number and bracket just before the token: "consist of-9 [(a) a ...".
_INLINE_AMENDMENT: Final = re.compile(r"(?:(?<=[\s-])\d{1,2}\s*)?\[\s*$")
# A sequence that jumps further than this is not numbering (a phone number in a footer,
# an amount in brackets); the token is ignored rather than flagged.
_MAX_JUMP: Final = 20

_LEVEL_ORDER: Final = (Level.SECTION, Level.SUBSECTION, Level.PARAGRAPH, Level.SUBPARAGRAPH)


@dataclass(slots=True)
class _Run:
    last: int | None = None
    suffix: str = ""


@dataclass(slots=True)
class _Numbering:
    runs: dict[Level, _Run] = field(default_factory=lambda: {lv: _Run() for lv in _LEVEL_ORDER})

    def reset_below(self, level: Level) -> None:
        for lower in _LEVEL_ORDER[_LEVEL_ORDER.index(level) + 1 :]:
            self.runs[lower] = _Run()

    def continues(self, level: Level, value: int) -> bool:
        last = self.runs[level].last
        return last is not None and value == last + 1

    def follows(self, level: Level, value: int) -> bool:
        """Continues the open run, or starts a new one."""
        return value == 1 or self.continues(level, value)


def _format(level: Level, value: int, suffix: str = "") -> str:
    if level is Level.SECTION:
        return f"{value}{suffix}."
    if level is Level.SUBSECTION:
        return f"({value})"
    if level is Level.PARAGRAPH:
        return f"({to_letter(value)})"
    return f"({to_roman(value)})"


@dataclass(frozen=True, slots=True)
class _Token:
    level: Level
    value: int
    suffix: str
    text: str
    start: int
    end: int


def _bracket_level(tok: str, state: _Numbering) -> tuple[Level, int] | None:
    """Which level "(tok)" belongs to. "(i)", "(v)", "(x)" and "(c)" are both letters and
    numerals; the open sequences decide, and a lone "(i)" starts numerals unless it is the
    letter after "(h)"."""
    if tok.isdigit():
        return Level.SUBSECTION, int(tok)
    roman, letter = roman_value(tok), letter_value(tok)
    if roman is not None and state.continues(Level.SUBPARAGRAPH, roman):
        return Level.SUBPARAGRAPH, roman
    paragraphs_open = state.runs[Level.PARAGRAPH].last is not None
    if letter is not None and paragraphs_open and state.follows(Level.PARAGRAPH, letter):
        return Level.PARAGRAPH, letter
    if roman is not None and (letter is None or len(tok) > 1 or tok == "i"):
        return Level.SUBPARAGRAPH, roman
    if letter is not None:
        return Level.PARAGRAPH, letter
    return None


def _plausible(state: _Numbering, level: Level, value: int) -> bool:
    last = state.runs[level].last
    if last is None:
        return level is Level.SECTION or value <= _MAX_JUMP
    return value <= last + _MAX_JUMP


def _inline_bracket(full: str, match: re.Match[str], state: _Numbering) -> tuple[Level, int] | None:
    """A bracketed number inside a block, if it opens a provision.

    After a sentence or list item ends (". (3) The", "; (b) the") it counts whatever its
    value, so gaps are seen. Anywhere else ("consist of(a) the", "by (a) promotion") it
    counts only when it continues a sequence or starts one, and never after a word that
    makes it a cross-reference."""
    found = _bracket_level(match["tok"], state)
    if found is None:
        return None
    before = _INLINE_AMENDMENT.sub("", full[: match.start()]).rstrip()
    if not before or before[-1] in ".;:—-]":
        return found
    if before[-1] in "),0123456789":
        return None
    word = _PREVIOUS_WORD.search(before)
    if word and word[1].lower() in ("and", "or"):
        # "; and (c)" closes a list; "(b) and (c)" or "(2), (3) and (4)" refer to one.
        return found if before[: word.start()].rstrip()[-1:] == ";" else None
    # "of(a)": glued to the word before, so the PDF lost the line break; not a reference.
    glued = match.start() > 0 and full[match.start() - 1].isalpha()
    if word and word[1].lower() in _REFERENCE_WORDS and not glued:
        return None
    level, value = found
    return found if state.follows(level, value) else None


def _tokens(full: str, state: _Numbering) -> Iterator[_Token]:
    """Numbering tokens of one block, in order. `state` is read to tell (i) the letter from
    (i) the numeral, so tokens must be consumed (and state updated) as they are yielded."""
    pos = _AMENDMENT_OPEN.match(full).end()  # type: ignore[union-attr]  # always matches
    if match := _SECTION_START.match(full, pos):
        if _plausible(state, Level.SECTION, int(match["num"])):
            end = match.start("suffix") + len(match["suffix"]) + 1
            yield _Token(
                Level.SECTION,
                int(match["num"]),
                match["suffix"],
                full[match.start() : end],
                match.start(),
                end,
            )
        pos = match.end()
    while match := _BRACKET_START.match(full, pos):
        found = _bracket_level(match["tok"], state)
        if found is None or not _plausible(state, *found):
            break
        start = match.start("tok") - 1
        yield _Token(*found, "", f"({match['tok']})", start, match.end("tok") + 1)
        pos = match.end()
    candidates = sorted(
        [(m, True) for m in _SECTION_INLINE.finditer(full, pos)]
        + [(m, False) for m in _BRACKET_INLINE.finditer(full, pos)],
        key=lambda item: item[0].start("num" if item[1] else "tok"),
    )
    for match, is_section in candidates:
        if is_section:
            value = int(match["num"])
            if not state.follows(Level.SECTION, value) or value == 1:
                continue
            before = full[: match.start()].rstrip(" [")
            word = _PREVIOUS_WORD.search(before)
            if word and word[1] in _REFERENCE_WORDS:
                # "under regulation 80." / "section 12. The"; a capitalised word is a
                # contents title ("197. Regulations 198. Independence of Commission").
                continue
            start = match.start("num")
            end = match.start("suffix") + len(match["suffix"]) + 1
            yield _Token(Level.SECTION, value, match["suffix"], full[start:end], start, end)
        else:
            found = _inline_bracket(full, match, state)
            if found is None or not _plausible(state, *found):
                continue
            yield _Token(*found, "", match.group(0), match.start(), match.end())


def _block_text(block: Block) -> str:
    return f"{block.marker} {block.text}" if block.marker else block.text


def _decimal_findings(
    page: PageExtraction, index: int, full: str, last: dict[tuple[int, ...], int]
) -> Iterator[Finding]:
    """Decimal numbers: each must be the next child of its parent ("6.4." after "6.3.").
    Inside a block, one that neither continues nor starts its parent's run is skipped as
    a reference; at the start of a block it always counts."""
    for match in _DECIMAL.finditer(full):
        parts = tuple(int(x) for x in match["num"].split("."))
        parent, child = parts[:-1], parts[-1]
        previous = last.get(parent)
        at_start = not full[: match.start()].strip(" [")
        expected = 1 if previous is None else previous + 1
        if child != expected and not at_start and child != 1:
            continue
        last[parent] = child
        for key in [k for k in last if len(k) > len(parent) and k[: len(parent)] == parent]:
            del last[key]  # a new "6.2." closes the children of "6.1."
        if child == expected or child == 1:
            continue
        block = page.blocks[index]
        shift = len(block.marker) + 1 if block.marker else 0
        start = match.start() - shift
        yield Finding(
            check=Check.NUMBERING_GAP if child > expected else Check.NUMBERING_REPEAT,
            page_no=page.page_no,
            block=index,
            start=start if start >= 0 else None,
            end=match.end() + 1 - shift if start >= 0 else None,
            level=Level.DECIMAL,
            found=f"{match['num']}.",
            expected=".".join(str(x) for x in (*parent, expected)) + ".",
        )


def check_numbering(pages: Sequence[PageExtraction]) -> list[Finding]:
    findings: list[Finding] = []
    state = _Numbering()
    decimal: dict[tuple[int, ...], int] = {}
    for page in pages:
        for index, block in enumerate(page.blocks):
            if block.label in _SKIPPED_LABELS:
                continue
            findings.extend(_decimal_findings(page, index, _block_text(block), decimal))
            for token in _tokens(_block_text(block), state):
                run = state.runs[token.level]
                last = run.last
                if token.value == 1 and not token.suffix:
                    pass  # a new run (see module docstring)
                elif last is None:
                    findings.append(
                        _numbering_finding(Check.NUMBERING_GAP, page, index, token, 1, "")
                    )
                elif token.suffix:
                    # An inserted section ("6A.") follows its base number or another insert.
                    if token.value != last:
                        check = (
                            Check.NUMBERING_GAP if token.value > last else Check.NUMBERING_REPEAT
                        )
                        findings.append(_numbering_finding(check, page, index, token, last, "A"))
                    elif token.suffix <= run.suffix:
                        findings.append(
                            _numbering_finding(
                                Check.NUMBERING_REPEAT,
                                page,
                                index,
                                token,
                                last,
                                chr(ord(run.suffix or "@") + 1),
                            )
                        )
                elif token.value > last + 1:
                    findings.append(
                        _numbering_finding(Check.NUMBERING_GAP, page, index, token, last + 1, "")
                    )
                elif token.value <= last:
                    findings.append(
                        _numbering_finding(Check.NUMBERING_REPEAT, page, index, token, last + 1, "")
                    )
                run.last, run.suffix = token.value, token.suffix
                state.reset_below(token.level)
    return findings


def _numbering_finding(
    check: Check, page: PageExtraction, index: int, token: _Token, expected: int, suffix: str
) -> Finding:
    block = page.blocks[index]
    # Offsets are into the block's own text; a token inside the split-off marker has none.
    shift = len(block.marker) + 1 if block.marker else 0
    start, end = token.start - shift, token.end - shift
    in_text = start >= 0
    return Finding(
        check=check,
        page_no=page.page_no,
        block=index,
        start=start if in_text else None,
        end=end if in_text else None,
        level=token.level,
        found=token.text,
        expected=_format(token.level, expected, suffix),
    )


# ---- numbers and time expressions on OCR lines -----------------------------------------

TIME_EXPRESSION: Final = re.compile(r"\d+\s*(hours?|days?|months?|years?)\b", re.IGNORECASE)
_NUMBER: Final = re.compile(r"\d+(?:[.,:/]\d+)*")
# A number OCR may have misread: digits together with letters it often reads for digits,
# directly before a time unit.
_SUSPECT_TIME: Final = re.compile(
    r"(?<![\w])(?=[\dOoIlSBZ]*\d)(?=[\dOoIlSBZ]*[OoIlSBZ])[\dOoIlSBZ]+\s*"
    r"(hours?|days?|months?|years?)\b",
    re.IGNORECASE,
)


def _spans(pattern: re.Pattern[str], text: str) -> Iterable[tuple[int, int]]:
    return ((m.start(), m.end()) for m in pattern.finditer(text))


def check_numbers(pages: Sequence[PageExtraction], confidence_min: float) -> list[Finding]:
    findings: list[Finding] = []
    for page in pages:
        if page.source is Source.TEXT_LAYER:
            continue  # nothing was recognised, so nothing has a confidence
        for index, line in enumerate(page.lines):
            for start, end in _spans(_SUSPECT_TIME, line.text):
                findings.append(
                    Finding(
                        check=Check.SUSPECT_DIGITS,
                        page_no=page.page_no,
                        line=index,
                        start=start,
                        end=end,
                        found=line.text[start:end],
                        confidence=line.confidence,
                    )
                )
            if line.confidence >= confidence_min:
                continue
            # Time expressions first; a bare number inside one is not reported again.
            spans = list(_spans(TIME_EXPRESSION, line.text))
            spans += [
                (s, e)
                for s, e in _spans(_NUMBER, line.text)
                if not any(ts <= s and e <= te for ts, te in spans)
            ]
            for start, end in sorted(spans):
                findings.append(
                    Finding(
                        check=Check.LOW_CONFIDENCE_NUMBER,
                        page_no=page.page_no,
                        line=index,
                        start=start,
                        end=end,
                        found=line.text[start:end],
                        confidence=line.confidence,
                    )
                )
    return findings


# ---- headings ----------------------------------------------------------------------------


def check_headings(pages: Sequence[PageExtraction]) -> list[Finding]:
    findings: list[Finding] = []
    for page in pages:
        for index, block in enumerate(page.blocks):
            if block.label in _SKIPPED_LABELS or not _is_heading(block):
                continue
            if parse_heading(_block_text(block)) is None:
                findings.append(
                    Finding(
                        check=Check.HEADING_UNPARSED,
                        page_no=page.page_no,
                        block=index,
                        start=0,
                        end=len(block.text),
                        found=block.text[:200],
                    )
                )
    return findings


def checks_key(tenant_id: uuid.UUID, document_id: uuid.UUID, version_id: uuid.UUID) -> str:
    """Next to the version's extracted pages; replaced whenever the checks run again."""
    return f"extracted/{tenant_id}/{document_id}/{version_id}/checks.json"


def run_checks(pages: Sequence[PageExtraction], *, confidence_min: float) -> CheckReport:
    """All targeted checks over a version's pages, which must be in page order."""
    ordered = sorted(pages, key=lambda p: p.page_no)
    findings = (
        check_numbering(ordered) + check_numbers(ordered, confidence_min) + check_headings(ordered)
    )
    findings.sort(key=lambda f: (f.page_no, f.block or 0, f.line or 0, f.start or 0))
    return CheckReport(confidence_min=confidence_min, findings=findings)
