"""M1.0e (owner, 2026-12-08): the uploader of a document version cannot publish it,
enforced in the database.

- document_version gains uploaded_by (NOT NULL), which must be the acting user.
- approval.decided_by must be the acting user (no deciding in someone else's name).
- A `publish` approval whose decided_by is the version's uploader is rejected.
- Exception: shared national documents (tenant_id NULL). The owner is the only
  platform_admin for the prototype and accepted that there is no second reviewer there
  (DECISIONS.md, 2026-12-08); a second platform_admin is required before the pilot, at
  which point this exception should be removed.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.util import await_only

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
ALTER TABLE content.document_version
  ADD COLUMN uploaded_by uuid NOT NULL REFERENCES identity.app_user(id);

CREATE FUNCTION app.document_version_uploader_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.uploaded_by IS DISTINCT FROM OLD.uploaded_by THEN
      RAISE EXCEPTION 'uploaded_by cannot be changed' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;
  IF current_user <> 'app_owner' AND NEW.uploaded_by IS DISTINCT FROM app.acting_user() THEN
    RAISE EXCEPTION 'uploaded_by must be the acting user' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER document_version_a_uploader_guard BEFORE INSERT OR UPDATE
  ON content.document_version
  FOR EACH ROW EXECUTE FUNCTION app.document_version_uploader_guard();

CREATE FUNCTION app.approval_four_eyes_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v record;
BEGIN
  IF current_user <> 'app_owner' AND NEW.decided_by IS DISTINCT FROM app.acting_user() THEN
    RAISE EXCEPTION 'decided_by must be the acting user' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.decision = 'publish' THEN
    SELECT uploaded_by, tenant_id INTO v
      FROM content.document_version WHERE id = NEW.version_id;
    IF v.tenant_id IS NOT NULL AND v.uploaded_by = NEW.decided_by THEN
      RAISE EXCEPTION 'the uploader of a document version cannot publish it'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER approval_a_four_eyes BEFORE INSERT ON content.approval
  FOR EACH ROW EXECUTE FUNCTION app.approval_four_eyes_guard();
"""


def _script(sql: str) -> None:
    """Multi-statement DDL on the migration's own connection (see 0001)."""
    driver_connection = op.get_bind().connection.driver_connection
    if driver_connection is None:
        raise RuntimeError("migration connection has no driver connection")
    await_only(driver_connection.execute(sql))


def upgrade() -> None:
    _script(UPGRADE)


def downgrade() -> None:
    raise NotImplementedError("0006 tightens security controls; rebuild instead of downgrading")
