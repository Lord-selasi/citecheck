"""S3 storage (SPEC §9.5): SSE-KMS on every write; bucket has block-public-access,
versioning, and Object Lock on audit-checkpoints/ and backups/ (infra/aws/README.md)."""

import asyncio
from typing import Any

import boto3
from botocore.exceptions import ClientError

from app.storage.base import (
    ObjectNotFoundError,
    check_deletable,
    check_expiry,
    validate_key,
)


class S3Storage:
    def __init__(self, bucket: str, region: str, client: Any | None = None) -> None:
        self._bucket = bucket
        self._client = client or boto3.client("s3", region_name=region)

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=validate_key(key),
            Body=data,
            ContentType=content_type,
            ServerSideEncryption="aws:kms",
        )

    async def get(self, key: str) -> bytes:
        try:
            response = await asyncio.to_thread(
                self._client.get_object, Bucket=self._bucket, Key=validate_key(key)
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise ObjectNotFoundError(key) from exc
            raise
        body: bytes = await asyncio.to_thread(response["Body"].read)
        return body

    async def presign(self, key: str, expires_in: int) -> str:
        check_expiry(expires_in)
        url: str = await asyncio.to_thread(
            self._client.generate_presigned_url,
            "get_object",
            Params={"Bucket": self._bucket, "Key": validate_key(key)},
            ExpiresIn=expires_in,
        )
        return url

    async def delete(self, key: str) -> None:
        check_deletable(validate_key(key))
        await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
