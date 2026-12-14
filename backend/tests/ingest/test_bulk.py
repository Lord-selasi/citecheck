"""Bulk upload manifest (owner, 2026-12-13): no fixed document set, metadata per file."""

import uuid
from pathlib import Path

import pytest

from app.ingest.bulk import ManifestError, ManifestRow, read_manifest, unit_index
from app.ingest.collections import build_index
from app.ingest.register import Audience

HQ, REGION_A, DUP_1, DUP_2 = (uuid.uuid4() for _ in range(4))
UNITS = unit_index([(HQ, "HQ"), (REGION_A, "Region A"), (DUP_1, "Traffic"), (DUP_2, "traffic ")])
LAW, CONSTITUTION, SHARED_CID, TENANT_CID = (uuid.uuid4() for _ in range(4))
COLLECTIONS = build_index(
    [
        (LAW, None, "Law"),
        (CONSTITUTION, LAW, "Constitution"),
        (SHARED_CID, None, "CID"),
        (TENANT_CID, None, "cid"),
    ]
)
HEADER = "file,title,short_title,doc_type,issuing_body,edition_label,edition_date,collection"
ROW = (
    "handbook.pdf,Police Handbook,Handbook,handbook,Ghana Police Service,2nd edition,"
    "2019-06-01,Law > Constitution"
)


@pytest.fixture
def sources(tmp_path: Path) -> Path:
    for name in ("handbook.pdf", "orders.pdf", "notes.txt"):
        (tmp_path / name).write_bytes(b"%PDF-1.7\n")
    return tmp_path


def read(sources: Path, text: str) -> tuple[list[ManifestRow], list[ManifestError]]:
    return read_manifest(sources, text.encode(), UNITS, COLLECTIONS)


def messages(errors: list[ManifestError]) -> list[str]:
    return [str(e) for e in errors]


def test_minimal_manifest_reads_with_defaults(sources: Path) -> None:
    rows, errors = read(sources, f"\ufeff{HEADER}\n{ROW}\n")
    assert errors == []
    (row,) = rows
    assert row.line == 2
    assert row.path == sources / "handbook.pdf"
    assert row.metadata.short_title == "Handbook"
    assert row.metadata.audience is Audience.TENANT
    assert row.metadata.version_label == "v1"
    assert row.metadata.collection == str(CONSTITUTION)


def test_units_resolve_by_name_or_id(sources: Path) -> None:
    text = (
        f"{HEADER},audience,audience_unit,audience_added_units,audience_added_subtrees\n"
        f"{ROW},unit_subtree, region a ,HQ; {DUP_1},{DUP_2}\n"
    )
    rows, errors = read(sources, text)
    assert errors == []
    assert rows[0].metadata.audience_unit_id == REGION_A
    assert rows[0].metadata.audience_added_unit_ids == (HQ, DUP_1)
    assert rows[0].metadata.audience_added_subtree_unit_ids == (DUP_2,)


def test_collection_by_path_or_id(sources: Path) -> None:
    by_id = ROW.replace("Law > Constitution", str(SHARED_CID))
    rows, errors = read(sources, f"{HEADER}\n{by_id}\n")
    assert errors == []
    assert rows[0].metadata.collection == str(SHARED_CID)
    spaced = ROW.replace("Law > Constitution", " law>CONSTITUTION ")
    assert read(sources, f"{HEADER}\n{spaced}\n")[0][0].metadata.collection == str(CONSTITUTION)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{HEADER}\n", "has no rows"),
        ("file,title\nhandbook.pdf,x\n", "missing column(s) short_title"),
        (f"{HEADER},colour\n{ROW},red\n", "unknown column(s) colour"),
        (f"{HEADER},title\n{ROW},x\n", "appears twice"),
        (f"{HEADER}\n{ROW},extra\n", "line 2: (row): more cells than columns"),
        (f"{HEADER}\n{ROW.replace('handbook.pdf', '../handbook.pdf')}\n", "without a path"),
        (f"{HEADER}\n{ROW.replace('handbook.pdf', 'notes.txt')}\n", "must be a .pdf"),
        (f"{HEADER}\n{ROW.replace('handbook.pdf', 'missing.pdf')}\n", "no such file"),
        (f"{HEADER}\n{ROW.replace(',handbook,', ',novel,')}\n", "line 2: doc_type:"),
        (
            f"{HEADER},audience,audience_unit\n{ROW},unit_subtree,Nowhere\n",
            "audience_unit: no unit has this name",
        ),
        (
            f"{HEADER},audience,audience_unit\n{ROW},unit_subtree,Traffic\n",
            "several units have this name",
        ),
        (
            f"{HEADER},audience,audience_unit\n{ROW},unit_subtree,{uuid.uuid4()}\n",
            "no unit has this id",
        ),
        (f"{HEADER},audience_added_units\n{ROW},HQ\n", "only for unit_subtree"),
        (
            f"{HEADER},audience,audience_unit,audience_added_units,audience_added_subtrees\n"
            f"{ROW},unit_subtree,Region A,HQ,HQ\n",
            "list a unit twice",
        ),
        (f"{HEADER}\n{ROW.replace('Law > Constitution', 'Law > Acts')}\n", "no collection has"),
        (f"{HEADER}\n{ROW.replace('Law > Constitution', 'CID')}\n", "several collections"),
        (f"{HEADER}\n{ROW.replace('Law > Constitution', 'Law >')}\n", "empty level"),
        (f"{HEADER}\n{ROW}\n{ROW.replace('Handbook,', 'Orders,')}\n", "line 3: file: same as"),
        (
            f"{HEADER}\n{ROW}\n{ROW.replace('handbook.pdf', 'orders.pdf')}\n",
            "line 3: short_title: same as line 2",
        ),
    ],
    ids=[
        "no-rows",
        "missing-column",
        "unknown-column",
        "duplicate-column",
        "extra-cells",
        "path-traversal",
        "not-pdf",
        "missing-file",
        "bad-doc-type",
        "unknown-unit",
        "ambiguous-unit",
        "unknown-unit-id",
        "added-units-on-tenant-document",
        "unit-in-both-lists",
        "unknown-collection",
        "ambiguous-collection",
        "empty-collection-level",
        "same-file-twice",
        "same-short-title-twice",
    ],
)
def test_bad_manifests_are_rejected(sources: Path, text: str, expected: str) -> None:
    rows, errors = read(sources, text)
    assert rows == []
    assert any(expected in m for m in messages(errors)), messages(errors)


def test_one_bad_row_rejects_the_whole_manifest(sources: Path) -> None:
    good = ROW
    bad = ROW.replace("handbook.pdf", "orders.pdf").replace("Handbook,", "Orders,")
    bad = bad.replace("2019-06-01", "not a date")
    rows, errors = read(sources, f"{HEADER}\n{good}\n{bad}\n")
    assert rows == []
    assert [e.line for e in errors] == [3]


def test_errors_never_echo_cell_values(sources: Path) -> None:
    secret_title = "Operation Night Owl"
    row = ROW.replace("Police Handbook", secret_title).replace("2019-06-01", "June")
    _, errors = read(sources, f"{HEADER}\n{row}\n")
    assert errors
    assert all(secret_title not in m and "June" not in m for m in messages(errors))


def test_oversized_and_non_utf8_manifests(sources: Path) -> None:
    big = read_manifest(sources, b"x" * (1024 * 1024 + 1), UNITS, COLLECTIONS)
    assert "larger than 1 MB" in str(big[1][0])
    assert "not UTF-8" in str(read_manifest(sources, b"\xff\xfe\x00", UNITS, COLLECTIONS)[1][0])
