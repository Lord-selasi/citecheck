"""Storage interface (BUILD_PLAN M0 task 6): local and S3 adapters behave the same."""

import io
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from app.core.config import Settings
from app.storage import build_storage
from app.storage.base import (
    DeleteForbiddenError,
    InvalidKeyError,
    ObjectNotFoundError,
    StorageError,
    validate_key,
)
from app.storage.local import LOCAL_URL_PREFIX, LocalStorage
from app.storage.s3 import S3Storage

KEY = b"k" * 32


@pytest.fixture
def local(tmp_path: Path) -> LocalStorage:
    return LocalStorage(tmp_path, KEY)


# --- key validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    ["../etc/passwd", "/abs/path", "a//b", "a/./b", "a/../b", "", "a\\b", "a b", ".hidden"],
)
def test_bad_keys_rejected(key: str) -> None:
    with pytest.raises(InvalidKeyError):
        validate_key(key)


@pytest.mark.parametrize(
    "key", ["originals/GPS/doc/v1.pdf", "pages/GPS/v1/0001.png", "audit-checkpoints/x.json"]
)
def test_good_keys_accepted(key: str) -> None:
    assert validate_key(key) == key


# --- local ----------------------------------------------------------------------------------


async def test_local_roundtrip(local: LocalStorage, tmp_path: Path) -> None:
    await local.put("pages/a/1.png", b"\x89PNG", "image/png")
    assert await local.get("pages/a/1.png") == b"\x89PNG"
    stored = tmp_path / "pages/a/1.png"
    assert stored.stat().st_mode & 0o777 == 0o600


async def test_local_missing_object(local: LocalStorage) -> None:
    with pytest.raises(ObjectNotFoundError):
        await local.get("nope/missing.bin")


async def test_local_traversal_blocked(local: LocalStorage) -> None:
    with pytest.raises(InvalidKeyError):
        await local.put("../outside.txt", b"x", "text/plain")


@pytest.mark.parametrize("key", ["audit-checkpoints/2026-12-06.json", "backups/db.dump"])
async def test_local_audit_and_backup_delete_forbidden(local: LocalStorage, key: str) -> None:
    await local.put(key, b"x", "application/octet-stream")
    with pytest.raises(DeleteForbiddenError):
        await local.delete(key)
    assert await local.get(key) == b"x"


async def test_local_delete_other_prefix(local: LocalStorage) -> None:
    await local.put("quarantine/upload.pdf", b"%PDF", "application/pdf")
    await local.delete("quarantine/upload.pdf")
    with pytest.raises(ObjectNotFoundError):
        await local.get("quarantine/upload.pdf")


async def test_local_presign_verifies_and_expires(local: LocalStorage) -> None:
    url = await local.presign("pages/a/1.png", 60)
    parsed = urlparse(url)
    assert parsed.path.startswith(LOCAL_URL_PREFIX)
    key = unquote(parsed.path.removeprefix(LOCAL_URL_PREFIX))
    query = parse_qs(parsed.query)
    expires, signature = int(query["expires"][0]), query["signature"][0]
    assert local.verify_presigned(key, expires, signature)
    assert not local.verify_presigned("pages/a/2.png", expires, signature)
    assert not local.verify_presigned(key, expires + 1, signature)
    assert not local.verify_presigned(key, int(time.time()) - 1, signature)


@pytest.mark.parametrize("seconds", [0, -5, 3601])
async def test_presign_expiry_bounds(local: LocalStorage, seconds: int) -> None:
    with pytest.raises(StorageError):
        await local.presign("pages/a/1.png", seconds)


def test_local_rejects_short_signing_key(tmp_path: Path) -> None:
    with pytest.raises(StorageError):
        LocalStorage(tmp_path, b"short")


# --- S3 (stubbed: no network, no AWS account) -------------------------------------------


@pytest.fixture
def s3_client() -> object:
    return boto3.client(
        "s3",
        region_name="eu-west-2",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # stub credentials, never sent anywhere
    )


async def test_s3_put_uses_kms(s3_client: object) -> None:
    with Stubber(s3_client) as stub:
        stub.add_response(
            "put_object",
            {},
            {
                "Bucket": "b",
                "Key": "originals/x.pdf",
                "Body": b"%PDF",
                "ContentType": "application/pdf",
                "ServerSideEncryption": "aws:kms",
            },
        )
        await S3Storage("b", "eu-west-2", client=s3_client).put(
            "originals/x.pdf", b"%PDF", "application/pdf"
        )
        stub.assert_no_pending_responses()


async def test_s3_get(s3_client: object) -> None:
    with Stubber(s3_client) as stub:
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(io.BytesIO(b"data"), 4)},
            {"Bucket": "b", "Key": "pages/1.png"},
        )
        assert await S3Storage("b", "eu-west-2", client=s3_client).get("pages/1.png") == b"data"


async def test_s3_missing_object(s3_client: object) -> None:
    with Stubber(s3_client) as stub:
        stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        with pytest.raises(ObjectNotFoundError):
            await S3Storage("b", "eu-west-2", client=s3_client).get("pages/none.png")


@pytest.mark.parametrize("key", ["audit-checkpoints/x.json", "backups/db.dump"])
async def test_s3_audit_delete_forbidden_without_calling_aws(s3_client: object, key: str) -> None:
    with Stubber(s3_client) as stub:  # no responses queued: any AWS call would fail
        with pytest.raises(DeleteForbiddenError):
            await S3Storage("b", "eu-west-2", client=s3_client).delete(key)
        stub.assert_no_pending_responses()


async def test_s3_presign(s3_client: object) -> None:
    url = await S3Storage("b", "eu-west-2", client=s3_client).presign("pages/1.png", 300)
    assert "X-Amz-Expires=300" in url or "Expires=" in url
    assert "pages/1.png" in url


def test_factory_picks_backend(tmp_path: Path) -> None:
    common = {"database_url": "postgresql+asyncpg://u:p@h/db", "redis_url": "redis://h"}
    local = build_storage(
        Settings.model_validate(
            {**common, "storage_url_signing_key": "k" * 32, "local_storage_dir": str(tmp_path)}
        )
    )
    assert isinstance(local, LocalStorage)
    s3 = build_storage(
        Settings.model_validate({**common, "storage_backend": "s3", "s3_bucket": "b"})
    )
    assert isinstance(s3, S3Storage)
