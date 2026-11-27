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

    server_version_num = int(
        bind.execute(sa.text("SHOW server_version_num;")).scalar_one()
    )
    # PostgreSQL 18+ supports NOT VALID FKs on partitioned tables; older versions reject them.
    supports_partitioned_not_valid = server_version_num >= 180000

    fk_specs = (
        (
            "endpoints",
            "fk_webhook_events_endpoint_id",
            "FOREIGN KEY (endpoint_id) REFERENCES endpoints(id) ON DELETE CASCADE",
            "DELETE FROM webhook_events "
            "WHERE NOT EXISTS ("
            "    SELECT 1 FROM endpoints e WHERE e.id = webhook_events.endpoint_id"
            ");",
        ),
        (
            "endpoint_destinations",
            "fk_webhook_events_destination_id",
            "FOREIGN KEY (destination_id) REFERENCES endpoint_destinations(id) ON DELETE SET NULL",
            "UPDATE webhook_events SET destination_id = NULL "
            "WHERE destination_id IS NOT NULL "
            "AND NOT EXISTS ("
            "    SELECT 1 FROM endpoint_destinations d "
            "    WHERE d.id = webhook_events.destination_id"
            ");",
        ),
    )

    for ref_table, constraint_name, fk_clause, cleanup_sql in fk_specs:
        has_fk = bind.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint "
                "WHERE conrelid = 'webhook_events'::regclass "
                "AND contype = 'f' "
                f"AND confrelid = '{ref_table}'::regclass"
            )
        ).fetchone()
        if has_fk:
            continue
        op.execute(cleanup_sql)
        not_valid_clause = " NOT VALID" if supports_partitioned_not_valid else ""
        op.execute(
            f"ALTER TABLE webhook_events "
            f"ADD CONSTRAINT {constraint_name} "
            f"{fk_clause}{not_valid_clause};"
        )
        if supports_partitioned_not_valid:
            op.execute(
                f"ALTER TABLE webhook_events "
                f"VALIDATE CONSTRAINT {constraint_name};"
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
