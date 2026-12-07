"""Filesystem storage for local development (SPEC §15). Never used in prod (config
refuses it)."""

import asyncio
import hashlib
import hmac
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from app.storage.base import (
    InvalidKeyError,
    ObjectNotFoundError,
    StorageError,
    check_deletable,
    check_expiry,
    validate_key,
)

LOCAL_URL_PREFIX = "/v1/storage/local/"


class LocalStorage:
    def __init__(self, root: str | Path, signing_key: bytes) -> None:
        if len(signing_key) < 16:
            raise StorageError("local storage signing key is too short")
        self._root = Path(root).resolve()
        self._signing_key = signing_key

    def _path(self, key: str) -> Path:
        path = (self._root / validate_key(key)).resolve()
        # Belt and braces after validate_key: the result must stay inside the root.
        if self._root not in path.parents:
            raise InvalidKeyError("invalid storage key")
        return path

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        path = self._path(key)
        await asyncio.to_thread(_atomic_write, path, data)

    async def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(key) from exc

    async def presign(self, key: str, expires_in: int) -> str:
        validate_key(key)
        check_expiry(expires_in)
        expires = int(time.time()) + expires_in
        signature = self._sign(key, expires)
        return f"{LOCAL_URL_PREFIX}{quote(key)}?expires={expires}&signature={signature}"

    def verify_presigned(self, key: str, expires: int, signature: str) -> bool:
        if expires < int(time.time()):
            return False
        return hmac.compare_digest(self._sign(key, expires), signature)

    async def delete(self, key: str) -> None:
        check_deletable(validate_key(key))
        path = self._path(key)
        try:
            await asyncio.to_thread(path.unlink)
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(key) from exc

    def _sign(self, key: str, expires: int) -> str:
        message = f"{key}\n{expires}".encode()
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
