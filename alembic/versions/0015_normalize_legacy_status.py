"""Normalize legacy uppercase event status values on SQLite

Pre-enum SQLite databases store EventStatus member names (PENDING, RETRYING,
DELIVERED) in webhook_events.status. The SQLAlchemy Enum type parses only the
lowercase values, so the runtime carried a normalizer in app/database.py.
This revision moves the fix into the migration chain and the runtime
normalizer is removed with it. PostgreSQL is a no-op: the native eventstatus
enum contains only the lowercase values.

Revision ID: 0015_normalize_legacy_status
Revises: 0014_payload_schema_drift
Create Date: 2026-11-09 19:20:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_normalize_legacy_status"
down_revision: Union[str, None] = "0014_payload_schema_drift"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Lowercase every legacy uppercase status value (SQLite only)."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    bind.execute(
        sa.text(
            "UPDATE webhook_events SET status = lower(status) "
            "WHERE status != lower(status)"
        )
    )


def downgrade() -> None:
    """No-op. Restoring legacy uppercase values is not wanted."""
    pass
