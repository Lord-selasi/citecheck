"""Fixtures shared by the ingestion job tests (they run in the GPS tenant: system_session
is always scoped to settings.tenant_code)."""

import uuid
from pathlib import Path

import asyncpg
import pytest

from app.storage.local import LocalStorage
from tests.conftest import active_user
from tests.ingest.test_register import grant
from tests.world import ensure_collection

JOB_COLLECTION = "Page split tests"


@pytest.fixture
async def gps(owner: asyncpg.Connection) -> uuid.UUID:
    tenant: uuid.UUID = await owner.fetchval("SELECT app.tenant_id_for_code('GPS')")
    return tenant


@pytest.fixture
async def curator(owner: asyncpg.Connection, gps: uuid.UUID) -> uuid.UUID:
    user = await active_user(owner, gps)
    await grant(owner, gps, user, ["documents.upload"])
    await ensure_collection(owner, gps, JOB_COLLECTION)
    return user


@pytest.fixture
def storage(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path, b"k" * 32)
