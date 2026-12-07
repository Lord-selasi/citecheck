"""Audit chain hashing and verification, in memory (SPEC §5.5)."""

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.audit.chain import (
    GENESIS_HASH,
    AuditDetailError,
    AuditRecord,
    canonical_json,
    compute_hash,
    validate_detail,
    verify_records,
)

TENANT = uuid.UUID("01a24ec5-0000-7000-8000-000000000001")


def build_chain(n: int) -> list[AuditRecord]:
    records: list[AuditRecord] = []
    prev = GENESIS_HASH
    start = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    for seq in range(1, n + 1):
        unsigned = AuditRecord(
            id=uuid.uuid4(),
            tenant_id=TENANT,
            seq=seq,
            actor_id=None,
            actor_role="system",
            action="login",
            target_type="user",
            target_id=str(seq),
            detail={"n": seq, "nested": {"b": [1, "x"], "a": None}},
            ip_hmac=None,
            created_at=start + timedelta(seconds=seq),
            prev_hash=prev,
        )
        record = dataclasses.replace(unsigned, hash=compute_hash(unsigned))
        records.append(record)
        prev = record.hash
    return records


def test_canonical_json_is_order_independent() -> None:
    assert canonical_json({"b": 1, "a": [2, {"d": 3, "c": "é"}]}) == canonical_json(
        {"a": [2, {"c": "é", "d": 3}], "b": 1}
    )
    assert canonical_json({"a": "é"}) == '{"a":"é"}'.encode()


def test_valid_chain_verifies() -> None:
    result = verify_records(build_chain(5))
    assert result.ok
    assert result.checked == 5
    assert result.last_seq == 5


def test_empty_chain_is_valid() -> None:
    assert verify_records([]).ok


def test_altered_detail_detected() -> None:
    chain = build_chain(5)
    chain[2] = dataclasses.replace(chain[2], detail={"n": 999})
    result = verify_records(chain)
    assert not result.ok
    assert result.first_bad_seq == 3
    assert result.reason is not None
    assert "hash" in result.reason


def test_altered_row_with_recomputed_hash_breaks_next_link() -> None:
    chain = build_chain(5)
    forged = dataclasses.replace(chain[2], actor_role="tenant_admin")
    chain[2] = dataclasses.replace(forged, hash=compute_hash(forged))
    result = verify_records(chain)
    assert not result.ok
    assert result.first_bad_seq == 4


def test_deleted_row_detected() -> None:
    chain = build_chain(5)
    del chain[1]
    result = verify_records(chain)
    assert not result.ok
    assert result.first_bad_seq == 2


def test_reordered_rows_detected() -> None:
    chain = build_chain(5)
    chain[1], chain[2] = chain[2], chain[1]
    assert not verify_records(chain).ok


@pytest.mark.parametrize(
    "detail",
    [{"score": 0.5}, {"x": [1.0]}, {"x": {"y": float("nan")}}, {"t": datetime.now(UTC)}],
)
def test_unsupported_detail_values_rejected(detail: dict[str, object]) -> None:
    with pytest.raises(AuditDetailError):
        validate_detail(detail)


def test_naive_timestamp_rejected() -> None:
    record = dataclasses.replace(build_chain(1)[0], created_at=datetime(2026, 12, 6))
    with pytest.raises(AuditDetailError):
        compute_hash(record)
