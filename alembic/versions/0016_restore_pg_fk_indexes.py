"""Restore PostgreSQL indexes and foreign keys on partitioned webhook_events

Revision ID: 0016_restore_pg_fk_indexes
Revises: 0015_normalize_legacy_status
Create Date: 2026-11-21 00:45:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016_restore_pg_fk_indexes"
down_revision: Union[str, None] = "0015_normalize_legacy_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Restore missing PG indexes and parent/partition FKs (no-op on SQLite)."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_events_idempotency_key "
        "ON webhook_events (idempotency_key);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_delivery_attempts_event_created_at "
        "ON delivery_attempts (event_created_at);"
    )

    has_endpoint_fk = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conrelid = 'webhook_events'::regclass "
            "AND contype = 'f' "
            "AND confrelid = 'endpoints'::regclass"
        )
    ).fetchone()
    if not has_endpoint_fk:
        op.execute(
            "DELETE FROM webhook_events "
            "WHERE NOT EXISTS ("
            "    SELECT 1 FROM endpoints e WHERE e.id = webhook_events.endpoint_id"
            ");"
        )
        op.execute(
            "ALTER TABLE webhook_events "
            "ADD CONSTRAINT fk_webhook_events_endpoint_id "
            "FOREIGN KEY (endpoint_id) REFERENCES endpoints(id) "
            "ON DELETE CASCADE NOT VALID;"
        )
        op.execute(
            "ALTER TABLE webhook_events "
            "VALIDATE CONSTRAINT fk_webhook_events_endpoint_id;"
        )

    has_destination_fk = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conrelid = 'webhook_events'::regclass "
            "AND contype = 'f' "
            "AND confrelid = 'endpoint_destinations'::regclass"
        )
    ).fetchone()
    if not has_destination_fk:
        op.execute(
            "UPDATE webhook_events SET destination_id = NULL "
            "WHERE destination_id IS NOT NULL "
            "AND NOT EXISTS ("
            "    SELECT 1 FROM endpoint_destinations d "
            "    WHERE d.id = webhook_events.destination_id"
            ");"
        )
        op.execute(
            "ALTER TABLE webhook_events "
            "ADD CONSTRAINT fk_webhook_events_destination_id "
            "FOREIGN KEY (destination_id) REFERENCES endpoint_destinations(id) "
            "ON DELETE SET NULL NOT VALID;"
        )
        op.execute(
            "ALTER TABLE webhook_events "
            "VALIDATE CONSTRAINT fk_webhook_events_destination_id;"
        )


def downgrade() -> None:
    """Drop restored PG indexes and foreign keys (no-op on SQLite)."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute(
        "ALTER TABLE webhook_events "
        "DROP CONSTRAINT IF EXISTS fk_webhook_events_destination_id;"
    )
    op.execute(
        "ALTER TABLE webhook_events "
        "DROP CONSTRAINT IF EXISTS fk_webhook_events_endpoint_id;"
    )
    op.execute("DROP INDEX IF EXISTS ix_delivery_attempts_event_created_at;")
    op.execute("DROP INDEX IF EXISTS ix_webhook_events_idempotency_key;")
