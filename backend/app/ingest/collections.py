"""The collection tree (owner, 2026-12-13): folders for organising and browsing.

Collections never affect access. A collection is written as a path of names separated by
">" ("Law > Constitution"), matched case-insensitively level by level, or given by id. A
path that matches nothing, or more than one collection (a shared and a tenant collection
can share a name), is an error, never a guess.

Every collection write needs documents.decide and a `collection_change` audit_event; the
database enforces both (migration 0009).
"""

import uuid
from collections.abc import Mapping
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.chain import AuditAction, append_audit_event
from app.core.ids import uuid7

SEPARATOR: Final = ">"
MAX_DEPTH: Final = 16
MAX_NAME: Final = 100


class CollectionError(ValueError):
    """Fixed wording only; safe to show the curator."""


def split_path(path: str) -> list[str]:
    parts = [p.strip() for p in path.split(SEPARATOR)]
    if not parts or any(not p for p in parts):
        raise CollectionError("a collection path has an empty level")
    if len(parts) > MAX_DEPTH:
        raise CollectionError(f"collections are at most {MAX_DEPTH} levels deep")
    if any(len(p) > MAX_NAME or not p.isprintable() for p in parts):
        raise CollectionError(f"a collection name is longer than {MAX_NAME} characters")
    return parts


def path_key(parts: list[str]) -> str:
    return f" {SEPARATOR} ".join(p.casefold() for p in parts)


def build_index(rows: list[tuple[uuid.UUID, uuid.UUID | None, str]]) -> dict[str, list[uuid.UUID]]:
    """(id, parent_id, name) rows -> path key -> ids. Ids index themselves too."""
    by_id = {row[0]: row for row in rows}
    index: dict[str, list[uuid.UUID]] = {}
    for collection_id in by_id:
        names: list[str] = []
        cursor: uuid.UUID | None = collection_id
        while cursor is not None and cursor in by_id and len(names) <= MAX_DEPTH:
            _, parent, name = by_id[cursor]
            names.append(name)
            cursor = parent
        if cursor is not None:
            continue  # parent not visible: the path cannot be written from here
        index.setdefault(path_key(list(reversed(names))), []).append(collection_id)
        index[str(collection_id)] = [collection_id]
    return index


async def collection_index(session: AsyncSession) -> dict[str, list[uuid.UUID]]:
    """Every collection visible in this session (own tenant and shared)."""
    rows = await session.execute(text("SELECT id, parent_id, name FROM content.collection"))
    return build_index([(r[0], r[1], r[2]) for r in rows])


def resolve(value: str, index: Mapping[str, list[uuid.UUID]]) -> uuid.UUID:
    value = value.strip()
    try:
        key = str(uuid.UUID(value))
    except ValueError:
        key = path_key(split_path(value))
    matches = index.get(key, [])
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CollectionError("no collection has this path")
    raise CollectionError("several collections have this path; use the collection id")


async def ensure_path(session: AsyncSession, actor_id: uuid.UUID, path: str) -> uuid.UUID:
    """Create the missing levels of `path` as tenant collections; returns the last one.

    Existing levels (own tenant or shared) are reused. Each new level is audited.
    """
    tenant_id = (await session.execute(text("SELECT app.current_tenant()"))).scalar_one()
    parts = split_path(path)
    index = await collection_index(session)
    parent: uuid.UUID | None = None
    for depth in range(1, len(parts) + 1):
        key = path_key(parts[:depth])
        found = index.get(key, [])
        if len(found) > 1:
            raise CollectionError("several collections have this path; use the collection id")
        if found:
            parent = found[0]
            continue
        new_id = uuid7()
        await session.execute(
            text(
                "INSERT INTO content.collection (id, tenant_id, parent_id, name) "
                "VALUES (:id, :t, :p, :n)"
            ),
            {"id": new_id, "t": tenant_id, "p": parent, "n": parts[depth - 1]},
        )
        await append_audit_event(
            session,
            action=AuditAction.COLLECTION_CHANGE,
            actor_id=actor_id,
            target_type="collection",
            target_id=str(new_id),
            detail={
                "change": "create",
                "parent_id": None if parent is None else str(parent),
                "name": parts[depth - 1],
            },
        )
        index[key] = [new_id]
        parent = new_id
    if parent is None:  # split_path guarantees at least one level
        raise CollectionError("a collection path has an empty level")
    return parent
