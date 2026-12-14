"""Bulk upload from a folder of PDFs and a metadata.csv (owner, 2026-12-13).

There is no fixed document set: the uploader supplies the metadata for every file. The
whole manifest is checked before anything is ingested, so a typo on row 9 never leaves
rows 1-8 half done. Units are named in the CSV (exact unit name, or the unit id); a name
that matches no unit, or several, is an error, never a guess.

The CSV columns are the metadata fields plus `file`. Unknown columns are rejected, like
unknown metadata fields. Lists (audience_added_units: this unit only;
audience_added_subtrees: this unit and every unit below it) are separated by semicolons.
`collection` is a path ("Law > Constitution") or a collection id; it must already exist
(`make collection`), so a typo cannot create a stray folder.
"""

import csv
import io
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from app.ingest.collections import CollectionError
from app.ingest.collections import resolve as resolve_collection
from app.ingest.register import DocumentMetadata

MANIFEST_NAME: Final = "metadata.csv"
MAX_MANIFEST_BYTES: Final = 1024 * 1024
MAX_ROWS: Final = 500

REQUIRED_COLUMNS: Final = (
    "file",
    "title",
    "short_title",
    "doc_type",
    "issuing_body",
    "edition_label",
    "edition_date",
    "collection",
)
OPTIONAL_COLUMNS: Final = (
    "classification",
    "audience",
    "audience_unit",
    "audience_added_units",
    "audience_added_subtrees",
    "version_label",
)


@dataclass(frozen=True, slots=True)
class ManifestRow:
    line: int
    path: Path
    metadata: DocumentMetadata


@dataclass(frozen=True, slots=True)
class ManifestError:
    line: int  # 1 is the header row; 0 is the manifest as a whole
    field: str
    message: str

    def __str__(self) -> str:
        where = "metadata.csv" if self.line == 0 else f"metadata.csv line {self.line}"
        return f"{where}: {self.field}: {self.message}"


class _UnitError(ValueError):
    pass


def unit_index(units: list[tuple[uuid.UUID, str]]) -> dict[str, list[uuid.UUID]]:
    """Unit name (case-insensitive, trimmed) -> every unit id with that name."""
    index: dict[str, list[uuid.UUID]] = {}
    for unit_id, name in units:
        index.setdefault(name.strip().casefold(), []).append(unit_id)
    return index


def _resolve_unit(value: str, units: Mapping[str, list[uuid.UUID]]) -> uuid.UUID:
    value = value.strip()
    try:
        unit_id = uuid.UUID(value)
    except ValueError:
        matches = units.get(value.strip().casefold(), [])
        if len(matches) == 1:
            return matches[0]
        problem = "no unit has this name" if not matches else "several units have this name"
        raise _UnitError(f"{problem}; use the unit id") from None
    if not any(unit_id in ids for ids in units.values()):
        raise _UnitError("no unit has this id")
    return unit_id


def _file_path(sources: Path, name: str) -> Path:
    # A bare file name inside the sources folder: no paths, no links, PDFs only.
    if not name or name != Path(name).name or name.startswith("."):
        raise ValueError("must be a file name in the sources folder, without a path")
    if not name.lower().endswith(".pdf"):
        raise ValueError("must be a .pdf file")
    path = sources / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("no such file in the sources folder")
    return path


def read_manifest(
    sources: Path,
    raw: bytes,
    units: Mapping[str, list[uuid.UUID]],
    collections: Mapping[str, list[uuid.UUID]],
) -> tuple[list[ManifestRow], list[ManifestError]]:
    """Parse and check every row. Rows are returned only if there are no errors at all."""
    if len(raw) > MAX_MANIFEST_BYTES:
        return [], [ManifestError(0, "(file)", "larger than 1 MB")]
    try:
        content = raw.decode("utf-8-sig")  # spreadsheet programs often add a BOM
    except UnicodeDecodeError:
        return [], [ManifestError(0, "(file)", "not UTF-8 text")]
    reader = csv.DictReader(io.StringIO(content, newline=""), strict=True)
    header = [h.strip() for h in reader.fieldnames or []]
    reader.fieldnames = header
    errors: list[ManifestError] = []
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    unknown = [c for c in header if c not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS]
    if missing:
        errors.append(ManifestError(1, "(header)", "missing column(s) " + ", ".join(missing)))
    if unknown:
        errors.append(ManifestError(1, "(header)", "unknown column(s) " + ", ".join(unknown)))
    if len(set(header)) != len(header):
        errors.append(ManifestError(1, "(header)", "a column appears twice"))
    if errors:
        return [], errors

    rows: list[ManifestRow] = []
    seen_files: dict[str, int] = {}
    seen_titles: dict[str, int] = {}
    try:
        records = list(reader)
    except csv.Error:
        return [], [ManifestError(reader.line_num, "(row)", "not valid CSV")]
    if not records:
        return [], [ManifestError(0, "(file)", "has no rows")]
    if len(records) > MAX_ROWS:
        return [], [ManifestError(0, "(file)", f"more than {MAX_ROWS} rows")]

    for offset, record in enumerate(records):
        line = offset + 2
        if None in record:  # more cells than header columns
            errors.append(ManifestError(line, "(row)", "more cells than columns"))
            continue
        cells = {k: (v or "").strip() for k, v in record.items()}
        row_errors: list[ManifestError] = []
        try:
            path = _file_path(sources, cells["file"])
        except ValueError as exc:
            row_errors.append(ManifestError(line, "file", str(exc)))
            path = sources
        fields: dict[str, object] = {
            k: v for k, v in cells.items() if v and k in REQUIRED_COLUMNS[1:] + OPTIONAL_COLUMNS
        }
        if "audience_unit" in fields:
            try:
                fields["audience_unit_id"] = _resolve_unit(cells["audience_unit"], units)
            except _UnitError as exc:
                row_errors.append(ManifestError(line, "audience_unit", str(exc)))
            del fields["audience_unit"]
        for column, field in (
            ("audience_added_units", "audience_added_unit_ids"),
            ("audience_added_subtrees", "audience_added_subtree_unit_ids"),
        ):
            if column not in fields:
                continue
            added: list[uuid.UUID] = []
            for part in cells[column].split(";"):
                if not part.strip():
                    continue
                try:
                    added.append(_resolve_unit(part, units))
                except _UnitError as exc:
                    row_errors.append(ManifestError(line, column, f"{part.strip()}: {exc}"))
            fields[field] = added
            del fields[column]
        if "collection" in fields:
            try:
                fields["collection"] = str(resolve_collection(cells["collection"], collections))
            except CollectionError as exc:
                row_errors.append(ManifestError(line, "collection", str(exc)))
        try:
            metadata = DocumentMetadata.model_validate(fields)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_url=False):
                field = ".".join(str(p) for p in error["loc"]) or "(metadata)"
                row_errors.append(ManifestError(line, field, error["msg"]))
        if not row_errors:
            for key, seen, what in (
                (cells["file"], seen_files, "file"),
                (metadata.short_title.casefold(), seen_titles, "short_title"),
            ):
                if key in seen:
                    row_errors.append(ManifestError(line, what, f"same as line {seen[key]}"))
                seen[key] = line
        if row_errors:
            errors.extend(row_errors)
        else:
            rows.append(ManifestRow(line, path, metadata))
    return ([], errors) if errors else (rows, [])
