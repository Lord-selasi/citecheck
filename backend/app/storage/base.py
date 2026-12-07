"""Object storage interface (BUILD_PLAN M0 task 6; SPEC §4, §9.5, §15).

Production uses S3; local development uses the filesystem behind the same interface.
Audit checkpoints and backups can never be deleted through the app: S3 Object Lock is the
real guarantee (infra/aws/README.md), this is the application-side refusal.
"""

import re
from typing import Final, Protocol

# Prefixes whose objects the application must never delete (SPEC §5.5, §9.5).
UNDELETABLE_PREFIXES: Final = ("audit-checkpoints/", "backups/")

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,1023}$")
PRESIGN_MAX_SECONDS: Final = 3600


class StorageError(Exception):
    pass


class InvalidKeyError(StorageError):
    pass


class ObjectNotFoundError(StorageError):
    pass


class DeleteForbiddenError(StorageError):
    pass


def validate_key(key: str) -> str:
    """Keys are relative, slash-separated, no empty/'.'/'..' segments."""
    if not _KEY_RE.fullmatch(key):
        raise InvalidKeyError("invalid storage key")
    if any(part in ("", ".", "..") for part in key.split("/")):
        raise InvalidKeyError("invalid storage key")
    return key


def check_deletable(key: str) -> None:
    if key.startswith(UNDELETABLE_PREFIXES):
        raise DeleteForbiddenError("objects under this prefix cannot be deleted")


def check_expiry(expires_in: int) -> None:
    if not 1 <= expires_in <= PRESIGN_MAX_SECONDS:
        raise StorageError(f"expires_in must be 1..{PRESIGN_MAX_SECONDS} seconds")


class ObjectStorage(Protocol):
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def presign(self, key: str, expires_in: int) -> str: ...

    async def delete(self, key: str) -> None: ...
