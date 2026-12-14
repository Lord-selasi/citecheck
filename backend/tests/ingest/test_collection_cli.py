"""`make collection` (owner, 2026-12-13): curators create collection paths and list them."""

import uuid

import asyncpg
import pytest

from scripts import collection
from tests.conftest import active_user
from tests.ingest.test_register import grant

pytestmark = pytest.mark.integration


async def service_number_with(owner: asyncpg.Connection, permissions: list[str]) -> str:
    gps: uuid.UUID = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    user = await active_user(owner, gps)
    if permissions:
        await grant(owner, gps, user, permissions)
    return "U" + user.hex[-12:]


async def test_curator_creates_path_once_and_lists_it(
    owner: asyncpg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    # GPS's seeded curator role already holds documents.decide.
    curator = await service_number_with(owner, ["documents.decide"])
    root = f"Law {uuid.uuid4().hex[:6]}"
    assert await collection.run(f"{root} > Constitution", False, curator) == 0
    first = capsys.readouterr().out
    assert await collection.run(f" {root.upper()}>constitution ", True, curator) == 0
    again = capsys.readouterr().out
    leaf = first.split("collection: ")[1].strip()
    assert f"collection: {leaf}" in again  # same leaf, nothing duplicated
    assert f"{root}  [" in again
    assert f"  Constitution  [{leaf}]" in again


async def test_officer_cannot_create_collections(
    owner: asyncpg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    officer = await service_number_with(owner, [])
    assert await collection.run("Law", False, officer) == collection.EXIT_NOT_ALLOWED
    assert "not allowed to manage collections" in capsys.readouterr().err


async def test_bad_path_is_rejected(
    owner: asyncpg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    curator = await service_number_with(owner, ["documents.decide"])
    assert await collection.run("Law >  > Acts", False, curator) == collection.EXIT_REJECTED
    assert "empty level" in capsys.readouterr().err
