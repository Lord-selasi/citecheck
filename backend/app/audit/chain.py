"""Tamper-evident audit chain (SPEC §5.5, BUILD_PLAN M0 task 7).

One chain per tenant. Each row stores
    hash = sha256(prev_hash || canonical_json(row without hash))
and `seq` is gap-free per tenant because appends serialise on a transaction-scoped
advisory lock for that tenant. Changing, removing or reordering any row breaks the chain
at that row. Truncating the newest rows is caught by comparing with the signed nightly
checkpoint (M5).
"""

import enum
import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import MissingTenantContextError
from app.core.ids import uuid7

GENESIS_HASH: Final = "0" * 64
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class AuditAction(enum.StrEnum):
    """SPEC §5.5 minimum list; the database CHECK constraint holds the same list."""

    LOGIN = "login"
    LOGIN_FAILED = "login_failed"
    INVITE_CREATED = "invite_created"
    INVITE_REDEEMED = "invite_redeemed"
    DEVICE_REGISTERED = "device_registered"
    DEVICE_REVOKED = "device_revoked"
    USER_DEACTIVATED = "user_deactivated"
    VIEW_SOURCE = "view_source"
    VIEW_PAGE_IMAGE = "view_page_image"
    UPLOAD = "upload"
    APPROVE = "approve"
    PUBLISH = "publish"
    RETIRE = "retire"
    WITHDRAW = "withdraw"
    ROLE_CHANGE = "role_change"
    LOG_READ_INVESTIGATION = "log_read_investigation"
    EXPORT_REQUESTED = "export_requested"
    EXPORT_APPROVED = "export_approved"
    EXPORT_REJECTED = "export_rejected"
    CONFIG_CHANGE = "config_change"
    PII_FILTER_FAILURE = "pii_filter_failure"
    VALIDATION_FAILURE_BURST = "validation_failure_burst"
    # Owner decision 4 (2026-12-07): every write to a shared national document.
    PLATFORM_ADMIN_WRITE = "platform_admin_write"
    # Owner rules 3 and 11 (2026-12-11): who may read a document, and unit/clearance moves.
    AUDIENCE_CHANGE = "audience_change"
    UNIT_TRANSFER = "unit_transfer"
    CLEARANCE_CHANGE = "clearance_change"
    COLLECTION_CHANGE = "collection_change"


class AuditDetailError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AuditRecord:
    id: uuid.UUID
    tenant_id: uuid.UUID
    seq: int
    actor_id: uuid.UUID | None
    actor_role: str | None
    action: str
    target_type: str | None
    target_id: str | None
    detail: Mapping[str, Any]
    ip_hmac: str | None
    created_at: datetime
    prev_hash: str
    hash: str = field(default="")


@dataclass(frozen=True, slots=True)
class ChainVerification:
    ok: bool
    checked: int
    last_seq: int
    last_hash: str
    first_bad_seq: int | None = None
    reason: str | None = None


def _check_detail_value(value: Any, path: str) -> None:
    # Floats are refused: their text form can change across a jsonb round trip, which
    # would make an honest row look tampered.
    if value is None or isinstance(value, bool | int | str):
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check_detail_value(item, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise AuditDetailError(f"detail key at {path} must be a string")
            _check_detail_value(item, f"{path}.{key}")
        return
    raise AuditDetailError(f"detail value at {path} has unsupported type {type(value).__name__}")


def validate_detail(detail: Mapping[str, Any]) -> dict[str, Any]:
    plain = dict(detail)
    _check_detail_value(plain, "detail")
    return plain


def canonical_json(obj: Any) -> bytes:
    """Sorted keys, no whitespace, UTF-8, no NaN: the same bytes for the same data."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _canonical_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise AuditDetailError("created_at must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def hashed_fields(record: AuditRecord) -> dict[str, Any]:
    """The row without `hash`, in canonical form."""
    return {
        "id": str(record.id),
        "tenant_id": str(record.tenant_id),
        "seq": record.seq,
        "actor_id": str(record.actor_id) if record.actor_id else None,
        "actor_role": record.actor_role,
        "action": record.action,
        "target_type": record.target_type,
        "target_id": record.target_id,
        "detail": dict(record.detail),
        "ip_hmac": record.ip_hmac,
        "created_at": _canonical_time(record.created_at),
        "prev_hash": record.prev_hash,
    }


def compute_hash(record: AuditRecord) -> str:
    digest = hashlib.sha256()
    digest.update(record.prev_hash.encode("ascii"))
    digest.update(canonical_json(hashed_fields(record)))
    return digest.hexdigest()


def verify_records(records: Iterable[AuditRecord]) -> ChainVerification:
    """Walk one tenant's chain in seq order and report the first broken row."""
    expected_seq = 1
    prev_hash = GENESIS_HASH
    checked = 0
    for record in records:
        if record.seq != expected_seq:
            return ChainVerification(
                ok=False,
                checked=checked,
                last_seq=expected_seq - 1,
                last_hash=prev_hash,
                first_bad_seq=expected_seq,
                reason=f"sequence gap: expected {expected_seq}, found {record.seq}",
            )
        if record.prev_hash != prev_hash:
            return ChainVerification(
                ok=False,
                checked=checked,
                last_seq=expected_seq - 1,
                last_hash=prev_hash,
                first_bad_seq=record.seq,
                reason="prev_hash does not match the previous row",
            )
        if compute_hash(record) != record.hash:
            return ChainVerification(
                ok=False,
                checked=checked,
                last_seq=expected_seq - 1,
                last_hash=prev_hash,
                first_bad_seq=record.seq,
                reason="row content does not match its hash",
            )
        prev_hash = record.hash
        expected_seq += 1
        checked += 1
    return ChainVerification(
        ok=True, checked=checked, last_seq=expected_seq - 1, last_hash=prev_hash
    )


async def _current_tenant(session: AsyncSession) -> uuid.UUID:
    tenant_id = (await session.execute(text("SELECT app.current_tenant()"))).scalar_one()
    if tenant_id is None:
        raise MissingTenantContextError("audit events need a tenant context")
    if not isinstance(tenant_id, uuid.UUID):
        raise MissingTenantContextError("unexpected tenant id type")
    return tenant_id


async def append_audit_event(
    session: AsyncSession,
    *,
    action: AuditAction,
    actor_id: uuid.UUID | None = None,
    actor_role: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
    ip_hmac: str | None = None,
) -> AuditRecord:
    """Append one event to the session's tenant chain, inside the caller's transaction.

    The tenant comes from the session's context, never from an argument, so an event can
    not be written into another tenant's chain. Holds the tenant's chain lock until the
    transaction ends, so call it late in the transaction.
    """
    if not isinstance(action, AuditAction):
        raise AuditDetailError("action must be an AuditAction")
    if ip_hmac is not None and not _HEX64.fullmatch(ip_hmac):
        raise AuditDetailError("ip_hmac must be 64 lowercase hex characters")
    clean_detail = validate_detail(detail or {})
    tenant_id = await _current_tenant(session)

    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('audit_chain:' || :tenant, 0))"),
        {"tenant": str(tenant_id)},
    )
    last = (
        await session.execute(
            text(
                "SELECT seq, hash FROM audit.audit_event WHERE tenant_id = :tenant "
                "ORDER BY seq DESC LIMIT 1"
            ),
            {"tenant": tenant_id},
        )
    ).one_or_none()
    seq, prev_hash = (last.seq + 1, last.hash) if last else (1, GENESIS_HASH)

    unsigned = AuditRecord(
        id=uuid7(),
        tenant_id=tenant_id,
        seq=seq,
        actor_id=actor_id,
        actor_role=actor_role,
        action=action.value,
        target_type=target_type,
        target_id=target_id,
        detail=clean_detail,
        ip_hmac=ip_hmac,
        # Microsecond precision matches timestamptz, so the stored value hashes the same.
        created_at=datetime.now(UTC),
        prev_hash=prev_hash,
    )
    record = AuditRecord(**{**hashed_fields_source(unsigned), "hash": compute_hash(unsigned)})
    await session.execute(
        text(
            "INSERT INTO audit.audit_event (id, tenant_id, seq, actor_id, actor_role, action, "
            "target_type, target_id, detail, ip_hmac, created_at, prev_hash, hash) VALUES "
            "(:id, :tenant_id, :seq, :actor_id, :actor_role, :action, :target_type, "
            ":target_id, CAST(:detail AS jsonb), :ip_hmac, :created_at, :prev_hash, :hash)"
        ),
        {
            **hashed_fields_source(record),
            "detail": canonical_json(clean_detail).decode("utf-8"),
            "hash": record.hash,
        },
    )
    return record


def hashed_fields_source(record: AuditRecord) -> dict[str, Any]:
    """Field values as stored (not canonicalised), for building rows and inserts."""
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "seq": record.seq,
        "actor_id": record.actor_id,
        "actor_role": record.actor_role,
        "action": record.action,
        "target_type": record.target_type,
        "target_id": record.target_id,
        "detail": record.detail,
        "ip_hmac": record.ip_hmac,
        "created_at": record.created_at,
        "prev_hash": record.prev_hash,
    }


async def verify_tenant_chain(session: AsyncSession) -> ChainVerification:
    """Verify the chain of the session's tenant (weekly job in M5; tests now)."""
    tenant_id = await _current_tenant(session)
    result = await session.stream(
        text(
            "SELECT id, tenant_id, seq, actor_id, actor_role, action, target_type, target_id, "
            "detail, ip_hmac, created_at, prev_hash, hash FROM audit.audit_event "
            "WHERE tenant_id = :tenant ORDER BY seq"
        ),
        {"tenant": tenant_id},
    )
    records = [AuditRecord(**dict(row._mapping)) async for row in result]
    return verify_records(records)
