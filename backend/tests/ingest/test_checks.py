"""SPEC §6 step 6: targeted checks. Flag the page, never fix the text.

Patterns here come from the seed documents (C.I. 76, the 1996-consolidated Constitution,
L.I. 2519 and the Service Instructions) as Docling extracted them.
"""

import pytest

from app.ingest.checks import (
    Check,
    HeadingKind,
    Level,
    check_headings,
    check_numbering,
    check_numbers,
    letter_value,
    parse_heading,
    roman_value,
    run_checks,
    to_roman,
    word_number,
)
from app.ingest.extraction import Block, Line, PageExtraction, Source

BOX = (0.0, 0.0, 10.0, 10.0)


def page(
    page_no: int,
    *blocks: str | Block,
    source: Source = Source.TEXT_LAYER,
    lines: list[Line] | None = None,
) -> PageExtraction:
    return PageExtraction(
        page_no=page_no,
        source=source,
        engine="test",
        ocr_confidence=None if source is Source.TEXT_LAYER else 0.95,
        width=595,
        height=842,
        blocks=[b if isinstance(b, Block) else Block(label="text", text=b) for b in blocks],
        lines=lines or [],
    )


def numbering(*pages: PageExtraction) -> list[tuple[Check, int, str | None, str | None]]:
    return [(f.check, f.page_no, f.found, f.expected) for f in check_numbering(pages)]


# ---- number forms ------------------------------------------------------------------------


def test_number_forms() -> None:
    assert [roman_value(t) for t in ("i", "iv", "ix", "xiv", "xl", "il", "iiii", "")] == [
        1,
        4,
        9,
        14,
        40,
        None,
        None,
        None,
    ]
    assert [to_roman(n) for n in (1, 4, 9, 14, 40)] == ["i", "iv", "ix", "xiv", "xl"]
    assert [letter_value(t) for t in ("a", "z", "aa", "bb", "ab")] == [1, 26, 27, 28, None]
    assert [word_number(t) for t in ("THREE", "Twenty-Three", "FIRST", "fifth", "tventy")] == [
        3,
        23,
        1,
        5,
        None,
    ]


# ---- numbering ---------------------------------------------------------------------------


def test_clean_numbering_across_pages_has_no_findings() -> None:
    # Section and subsection numbers as Docling gives them: split into the marker, at the
    # start of the text, or inside a block after a sentence ends.
    assert (
        numbering(
            page(
                1,
                Block(label="list_item", marker="1.", text="(1) The Service shall have Units."),
                Block(label="list_item", marker="(2)", text="The Directorates are"),
                "(a) Administration;",
                "(b) Criminal Investigations; and",
                "(c) Operations.",
                "2. (1) The Service shall have posts. (2) The number of staff is fixed.",
            ),
            page(2, "the Board. (3) The quorum for a meeting of the Board is seven."),
            page(3, "3.There is established a Police Management Board."),
        )
        == []
    )


def test_gap_and_repeat_are_flagged_with_expected_number() -> None:
    found = numbering(
        page(1, "1. Interpretation", "2. Application"),
        page(2, "4. Arrest", "(a) Administration;", "(b) Audit;", "(b) Medical;"),
    )
    assert found == [
        (Check.NUMBERING_GAP, 2, "4.", "3."),
        (Check.NUMBERING_REPEAT, 2, "(b)", "(c)"),
    ]


def test_finding_points_at_the_span() -> None:
    pages = [
        page(1, "1. Arrest", "(1) A person. (2) The officer. (4) The officer shall record it.")
    ]
    [finding] = check_numbering(pages)
    text = pages[0].blocks[1].text
    assert (finding.block, finding.level) == (1, Level.SUBSECTION)
    assert finding.start is not None and finding.end is not None
    assert text[finding.start : finding.end] == "(4)"


def test_number_in_a_split_off_marker_has_no_offsets() -> None:
    [finding] = check_numbering(
        [page(1, "1. A", Block(label="list_item", marker="3.", text="Chief Staff Officer"))]
    )
    assert (finding.found, finding.start, finding.end) == ("3.", None, None)


def test_a_number_one_starts_a_new_run() -> None:
    # A contents page lists every section, then the body numbers them again from 1.
    contents = page(1, "1. Structure", "2. Posts and ranks", "3. Head of the Service")
    body = page(2, "1. (1) The Service shall", "2. The Council shall", "3. The IGP is the Head")
    assert numbering(contents, body) == []


def test_first_number_that_is_not_one_is_a_gap() -> None:
    assert numbering(page(1, "9. Station diary")) == [(Check.NUMBERING_GAP, 1, "9.", "1.")]


def test_cross_references_are_not_numbering() -> None:
    assert (
        numbering(
            page(
                1,
                "1. (1) Subject to clause (3) of this article, a person may apply.",
                "(2) Without limiting sub-regulations (2), (3) and (4), the IGP may act.",
                "(3) Under article 203 (2) and (3) of the Constitution and paragraphs (b) "
                "and (c) of regulation 7, the Council shall act.",
            )
        )
        == []
    )


def test_list_items_glued_to_the_previous_word_count() -> None:
    # The PDF lost the line break: "consist of(a) the President".
    text = "(1) The Cabinet shall consist of(a) the President; (b) the Vice-President; (c) not"
    assert numbering(page(1, "1. Cabinet", text, "(d) Ministers of State.")) == []


def test_list_closed_with_and_after_a_semicolon_counts() -> None:
    text = "(1) The Board consists of (a) the IGP; (b) the Deputy; and (d) others."
    found = numbering(page(1, "1. Board", text))
    assert found == [(Check.NUMBERING_GAP, 1, "(d)", "(c)")]


def test_letters_and_numerals_are_told_apart() -> None:
    letters = [f"({chr(c)}) item;" for c in range(ord("a"), ord("k"))]  # (a) ... (j)
    assert numbering(page(1, "1. Ranks", "(1) Ranks are", *letters)) == []
    nested = ["(1) The duties are", "(a) to patrol;", "(i) by day;", "(ii) by night;"]
    nested += ["(iii) on holidays;", "(b) to record;", "(c) to report."]
    assert numbering(page(1, "1. Duties", *nested)) == []
    skipped = ["(1) The duties are", "(a) to patrol;", "(i) by day;", "(iii) by night;"]
    assert numbering(page(1, "1. Duties", *skipped)) == [(Check.NUMBERING_GAP, 1, "(iii)", "(ii)")]


def test_amendment_markers_do_not_hide_numbers() -> None:
    # 1996-consolidated Constitution: note number, then the bracketed amended text.
    assert (
        numbering(
            page(
                1,
                "1. PERSONS ENTITLED TO BE REGISTERED AS CITIZENS.",
                '1 [2. "DUAL CITIZENSHIP.',
                "(1) A citizen of Ghana may hold the citizenship of any other country.",
                "(2) Without prejudice to article 94 (2) (a), no citizen shall qualify.",
                "citizen of Ghana.] 3. CITIZENSHIP LAWS BY PARLIAMENT. (1) Parliament may",
                "3 [(2) Parliament may by law provide.",
                "4. THE POLICE COUNCIL. There shall be a Council which shall consist of-9 "
                "[(a) a chairman;] (b) the Minister responsible for internal affairs;",
            )
        )
        == []
    )


def test_inserted_sections_follow_their_base_number() -> None:
    assert numbering(page(1, "1. Citizenship", "1A. Dual citizenship", "2. Registration")) == []
    assert numbering(page(1, "1. A", "1A. B", "1A. C")) == [
        (Check.NUMBERING_REPEAT, 1, "1A.", "1B.")
    ]


def test_contents_page_numbers_inside_one_block_follow_on() -> None:
    contents = "108. Settlement of Financial Matters 109. Professional Organisations "
    contents += "110. Standing Orders of Parliament"
    assert numbering(page(1, "107. Rules", contents, "111. Committees")) == [
        (Check.NUMBERING_GAP, 1, "107.", "1.")
    ]


def test_large_jumps_are_not_numbering() -> None:
    # The publisher's telephone number in a footer.
    assert numbering(page(1, "1. Arrest", "(1) A person.", "(212) 726-6000")) == []


def test_page_furniture_is_skipped() -> None:
    header = Block(label="page_header", text="4. POLICE SERVICE REGULATIONS")
    assert numbering(page(1, "1. A", header, "2. B")) == []


# ---- numbers on OCR lines --------------------------------------------------------------


def ocr_page(*lines: tuple[str, float]) -> PageExtraction:
    return page(
        3,
        source=Source.OCR,
        lines=[Line(text=t, confidence=c, bbox=BOX) for t, c in lines],
    )


def test_low_confidence_time_expressions_and_numbers_are_flagged() -> None:
    pages = [
        ocr_page(
            ("brought before a court within 48 hours of arrest", 0.82),
            ("detained for 14 days under section 203", 0.85),
            ("within 72 hours", 0.97),
        )
    ]
    found = [(f.check, f.line, f.found) for f in check_numbers(pages, 0.9)]
    assert found == [
        (Check.LOW_CONFIDENCE_NUMBER, 0, "48 hours"),
        (Check.LOW_CONFIDENCE_NUMBER, 1, "14 days"),
        (Check.LOW_CONFIDENCE_NUMBER, 1, "203"),
    ]
    first = check_numbers(pages, 0.9)[0]
    assert first.confidence == pytest.approx(0.82)
    assert pages[0].lines[0].text[first.start : first.end] == "48 hours"


def test_digits_misread_as_letters_are_flagged_at_any_confidence() -> None:
    pages = [ocr_page(("within l2 hours and 4O days", 0.99), ("after 12 hours", 0.99))]
    found = [(f.check, f.found) for f in check_numbers(pages, 0.9)]
    assert found == [(Check.SUSPECT_DIGITS, "l2 hours"), (Check.SUSPECT_DIGITS, "4O days")]


def test_text_layer_numbers_are_not_checked() -> None:
    text_page = page(1, "within 48 hours")
    assert check_numbers([text_page], 0.9) == []


# ---- headings ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind", "number"),
    [
        ("PART IV—OFFENCES", HeadingKind.PART, 4),
        ("Part 2 General", HeadingKind.PART, 2),
        ("CHAPTER TWENTY-THREE COMMISSIONS OF INQUIRY", HeadingKind.CHAPTER, 23),
        ("CHAPTER 5", HeadingKind.CHAPTER, 5),
        ("FIRST SCHEDULE", HeadingKind.SCHEDULE, 1),
        ("SCHEDULE 3", HeadingKind.SCHEDULE, 3),
        ("SCHEDULE", HeadingKind.SCHEDULE, None),
        ("12. Detention", HeadingKind.SECTION, 12),
        ("Structure of the Service", HeadingKind.TITLE, None),
    ],
)
def test_headings_parse(text: str, kind: HeadingKind, number: int | None) -> None:
    heading = parse_heading(text)
    assert heading is not None
    assert (heading.kind, heading.number) == (kind, number)


@pytest.mark.parametrize(
    "text",
    ["CHAPTER", "PART Il", "CHAPTER TVVENTY", "l2. Detention", "1O. Arrest", "%% 4 ~ ##", ""],
)
def test_headings_that_fail_to_parse(text: str) -> None:
    assert parse_heading(text) is None


def test_heading_check_flags_only_headings() -> None:
    pages = [
        page(
            1,
            Block(label="section_header", text="l2. Detention"),
            Block(label="section_header", text="Structure of the Service"),
            "CHAPTER",  # plain text, but a Chapter heading by its wording
            "%% 4 ~ ##",  # garbled, but not a heading: the confidence checks cover it
        )
    ]
    found = [(f.check, f.block, f.found) for f in check_headings(pages)]
    assert found == [
        (Check.HEADING_UNPARSED, 0, "l2. Detention"),
        (Check.HEADING_UNPARSED, 2, "CHAPTER"),
    ]


# ---- the report --------------------------------------------------------------------------


def test_report_orders_findings_and_lists_flagged_pages() -> None:
    pages = [
        page(2, "3. B", Block(label="section_header", text="PART Il")),
        page(1, "1. A"),
        ocr_page(("within 48 hours", 0.5)),
    ]
    report = run_checks(pages, confidence_min=0.9)
    assert report.flagged_pages == [2, 3]
    assert [f.check for f in report.findings] == [
        Check.NUMBERING_GAP,
        Check.HEADING_UNPARSED,
        Check.LOW_CONFIDENCE_NUMBER,
    ]
    assert report.confidence_min == 0.9


# ---- decimal numbering (the Attorney-General's Directive) ------------------------------


def test_decimal_numbering_follows_its_parent() -> None:
    pages = [
        page(
            1,
            "1.",
            "The Office has observed recurring practices. 2.",  # web layout: number trails
            "Every investigation must be lawful. 3.",
            "This Directive restates the requirements.",
            Block(label="list_item", marker="3.1.", text="the 1992 Constitution;"),
            "3.2. the Criminal Offences Act, 1960 (Act 29); and",
            "3.3.",
            "23.3.1. the number of persons arrested;",  # a new parent starts at 1
            "23.3.2. every detention beyond forty-eight hours (paragraph 5.9).",
        )
    ]
    assert numbering(*pages) == []


def test_decimal_gap_and_repeat() -> None:
    found = numbering(page(1, "1. A", "1.1. B", "1.3. C", "1.3. D", "1.4. E"))
    assert found == [
        (Check.NUMBERING_GAP, 1, "1.3.", "1.2."),
        (Check.NUMBERING_REPEAT, 1, "1.3.", "1.4."),
    ]
    [gap, _] = check_numbering([page(1, "1. A", "1.1. B", "1.3. C", "1.3. D", "1.4. E")])
    assert gap.level is Level.DECIMAL


def test_a_section_mentioned_in_a_sentence_is_not_numbering() -> None:
    assert numbering(page(1, "1. Funds", "2. The fund is kept under regulation 3. It is")) == []


def test_decimal_headings_parse() -> None:
    heading = parse_heading("19.1.")
    assert heading is not None and (heading.kind, heading.number) == (HeadingKind.DECIMAL, 1)
    heading = parse_heading("23.3.1. Reports")
    assert heading is not None and heading.title == "Reports"
