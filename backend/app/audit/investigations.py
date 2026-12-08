"""Investigation reads of original questions (SPEC §10; owner decision M1.0c).

The only way to see an original (unmasked, encrypted) question: an auditor gives a case
reference and a written reason, the read is audited as `log_read_investigation`, and the
database records it for the tenant_admin's monthly report. The database enforces all of
this (migration 0005); this module is the application's single caller.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.chain import AuditAction, append_audit_event
from app.core.ids import uuid7

CASE_REFERENCE_LENGTH = (3, 100)
REASON_LENGTH = (20, 2000)


class InvestigationRequestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class InvestigationReadRow:
    read_at: datetime
    auditor_id: uuid.UUID
    auditor_name: str
    query_id: uuid.UUID
    case_reference: str
    reason: str


def _checked(value: str, name: str, bounds: tuple[int, int]) -> str:
    cleaned = value.strip()
    if not bounds[0] <= len(cleaned) <= bounds[1]:
        raise InvestigationRequestError(f"{name} must be {bounds[0]}-{bounds[1]} characters")
    return cleaned


async def read_original_question(
    session: AsyncSession,
    *,
    query_id: uuid.UUID,
    query_created_at: datetime,
    case_reference: str,
    reason: str,
) -> bytes | None:
    """Return the encrypted original question for an investigation, or None if the
    query had no original stored. Must run in a tenant session for the auditor."""
    case_reference = _checked(case_reference, "case reference", CASE_REFERENCE_LENGTH)
    reason = _checked(reason, "reason", REASON_LENGTH)
    actor = (await session.execute(text("SELECT app.acting_user()"))).scalar_one()
    await append_audit_event(
        session,
        action=AuditAction.LOG_READ_INVESTIGATION,
        actor_id=actor,
        actor_role="auditor",
        target_type="query",
        target_id=str(query_id),
        detail={"case_reference": case_reference, "reason": reason},
    )
    ciphertext = (
        await session.execute(
            text(
                "SELECT activity.read_question_original(:read_id, :query_id, :created_at, "
                ":case_reference, :reason)"
            ),
            {
                "read_id": uuid7(),
                "query_id": query_id,
                "created_at": query_created_at,
                "case_reference": case_reference,
                "reason": reason,
            },
        )
    ).scalar_one()
    return bytes(ciphertext) if ciphertext is not None else None


async def monthly_investigation_report(
    session: AsyncSession, month: date
) -> list[InvestigationReadRow]:
    """All investigation reads in `month` for the session's tenant (tenant_admin only)."""
    rows = await session.execute(
        text("SELECT * FROM activity.investigation_report(:month)"), {"month": month}
    )
    return [InvestigationReadRow(**dict(row._mapping)) for row in rows]
