"""Storage factory: the configured backend behind one interface."""

from app.core.config import Settings
from app.storage.base import ObjectStorage
from app.storage.local import LocalStorage
from app.storage.s3 import S3Storage


def build_storage(settings: Settings) -> ObjectStorage:
    if settings.storage_backend == "s3":
        return S3Storage(settings.s3_bucket, settings.aws_region)
    if settings.storage_url_signing_key is None:  # also enforced by Settings
        raise RuntimeError("STORAGE_URL_SIGNING_KEY is required for local storage")
    return LocalStorage(
        settings.local_storage_dir,
        settings.storage_url_signing_key.get_secret_value().encode(),
    )
