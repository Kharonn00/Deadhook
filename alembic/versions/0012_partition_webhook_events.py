"""Partition webhook_events and add composite foreign key on delivery_attempts

Revision ID: 0012_partition_webhook_events
Revises: 0011_add_totp_last_used_step
Create Date: 2026-11-05 23:25:00.000000

"""
from datetime import timezone
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0012_partition_webhook_events"
down_revision: Union[str, None] = "0011_add_totp_last_used_step"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    is_sqlite = bind.dialect.name == "sqlite"
    is_pg = bind.dialect.name == "postgresql"

    # 1. Add event_created_at to delivery_attempts if missing
    attempt_cols = {col["name"] for col in inspector.get_columns("delivery_attempts")}
    if "event_created_at" not in attempt_cols:
        if is_sqlite:
            with op.batch_alter_table("delivery_attempts") as batch_op:
                batch_op.add_column(
                    sa.Column("event_created_at", sa.DateTime(timezone=True), nullable=True)
                )
        else:
            op.add_column(
                "delivery_attempts",
                sa.Column("event_created_at", sa.DateTime(timezone=True), nullable=True),
            )

    # 2. Backfill event_created_at from parent webhook_events
    bind.execute(sa.text("""
        UPDATE delivery_attempts
        SET event_created_at = (
            SELECT created_at FROM webhook_events WHERE webhook_events.id = delivery_attempts.event_id
        )
        WHERE event_created_at IS NULL;
    """))

    # Fall back any remaining NULL values to CURRENT_TIMESTAMP
    bind.execute(sa.text("""
        UPDATE delivery_attempts
        SET event_created_at = CURRENT_TIMESTAMP
        WHERE event_created_at IS NULL;
    """))

    # 2b. Enforce NOT NULL now that every row has a value. The model declares
    # this column non-nullable, and a NULL key part would bypass the composite
    # foreign key: MATCH SIMPLE skips the check when any key column is NULL.
    if is_sqlite:
        with op.batch_alter_table("delivery_attempts") as batch_op:
            batch_op.alter_column(
                "event_created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
            )
    else:
        op.alter_column(
            "delivery_attempts",
            "event_created_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )

    # 3. Create composite index on delivery_attempts(event_id, event_created_at)
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("delivery_attempts")}
    if "idx_delivery_attempts_event" not in existing_indexes:
        op.create_index(
            "idx_delivery_attempts_event",
            "delivery_attempts",
            ["event_id", "event_created_at"],
        )

    # 4. PostgreSQL native table partitioning
    if is_pg:
        # Check if already partitioned
        check_partitioned = bind.execute(sa.text("""
            SELECT 1 FROM pg_partitioned_table pt
            JOIN pg_class c ON pt.partrelid = c.oid
            WHERE c.relname = 'webhook_events';
        """)).fetchone()

        if not check_partitioned:
            # Drop existing foreign keys referencing webhook_events
            fks = inspector.get_foreign_keys("delivery_attempts")
            for fk in fks:
                if fk.get("referred_table") == "webhook_events":
                    op.drop_constraint(fk["name"], "delivery_attempts", type_="foreignkey")

            # Rename legacy table
            op.execute("ALTER TABLE webhook_events RENAME TO webhook_events_legacy;")

            # Drop old indexes on legacy table to avoid naming collisions
            old_indexes = [
                "ix_webhook_events_endpoint_id",
                "ix_webhook_events_destination_id",
                "ix_webhook_events_parent_event_id",
                "ix_webhook_events_status",
                "ix_webhook_events_next_retry_at",
                "ix_webhook_events_created_at",
                "idx_worker_poll",
                "idx_retention_sweep",
            ]
            for idx_name in old_indexes:
                op.execute(f"DROP INDEX IF EXISTS {idx_name};")

            # Create partitioned table
            op.execute("""
                CREATE TABLE webhook_events (
                    id VARCHAR(36) NOT NULL,
                    endpoint_id VARCHAR(36) NOT NULL,
                    destination_id VARCHAR(36),
                    destination_name VARCHAR(100),
                    parent_event_id VARCHAR(36),
                    http_method VARCHAR(10) DEFAULT 'POST' NOT NULL,
                    headers JSON NOT NULL,
                    raw_payload BYTEA NOT NULL,
                    content_type VARCHAR(255),
                    query_params JSON NOT NULL,
                    source_ip VARCHAR(45),
                    status eventstatus NOT NULL,
                    attempts_count INTEGER DEFAULT 0 NOT NULL,
                    next_retry_at TIMESTAMP WITH TIME ZONE,
                    last_error TEXT,
                    last_status_code INTEGER,
                    manual_replay_count INTEGER DEFAULT 0 NOT NULL,
                    idempotency_key VARCHAR(255),
                    is_duplicate BOOLEAN DEFAULT false NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    PRIMARY KEY (id, created_at)
                ) PARTITION BY RANGE (created_at);
            """)

            # Recreate indexes on partitioned table
            op.create_index("ix_webhook_events_endpoint_id", "webhook_events", ["endpoint_id"])
            op.create_index("ix_webhook_events_destination_id", "webhook_events", ["destination_id"])
            op.create_index("ix_webhook_events_parent_event_id", "webhook_events", ["parent_event_id"])
            op.create_index("ix_webhook_events_status", "webhook_events", ["status"])
            op.create_index("ix_webhook_events_next_retry_at", "webhook_events", ["next_retry_at"])
            op.create_index("ix_webhook_events_created_at", "webhook_events", ["created_at"])
            op.create_index("idx_worker_poll", "webhook_events", ["status", "next_retry_at"])
            op.create_index("idx_retention_sweep", "webhook_events", ["status", "created_at"])

            # Create one partition per month that the legacy data covers, and
            # copy afterwards. A DEFAULT partition that already holds rows for
            # the current month blocks CREATE TABLE ... PARTITION OF for that
            # month: PostgreSQL raises "updated partition constraint for default
            # partition would be violated by some row". Partition maintenance
            # only logs that error, so the month would stay unpartitioned.
            months = bind.execute(
                sa.text(
                    "SELECT DISTINCT date_trunc('month', created_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS m "
                    "FROM webhook_events_legacy ORDER BY m"
                )
            ).fetchall()
            for (month_start,) in months:
                if month_start.tzinfo is None:
                    month_start = month_start.replace(tzinfo=timezone.utc)
                if month_start.month == 12:
                    next_month = month_start.replace(
                        year=month_start.year + 1, month=1
                    )
                else:
                    next_month = month_start.replace(month=month_start.month + 1)
                name = f"webhook_events_y{month_start.year}m{month_start.month:02d}"
                op.execute(
                    f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF webhook_events "
                    f"FOR VALUES FROM ('{month_start.isoformat()}') "
                    f"TO ('{next_month.isoformat()}');"
                )

            # Safety net for a row outside the ranges above.
            op.execute(
                "CREATE TABLE IF NOT EXISTS webhook_events_default "
                "PARTITION OF webhook_events DEFAULT;"
            )

            # Copy data from legacy table into partitioned table
            op.execute("""
                INSERT INTO webhook_events (
                    id, endpoint_id, destination_id, destination_name, parent_event_id,
                    http_method, headers, raw_payload, content_type, query_params,
                    source_ip, status, attempts_count, next_retry_at, last_error,
                    last_status_code, manual_replay_count, idempotency_key, is_duplicate,
                    created_at, updated_at
                )
                SELECT
                    id, endpoint_id, destination_id, destination_name, parent_event_id,
                    http_method, headers, raw_payload, content_type, query_params,
                    source_ip, status, attempts_count, next_retry_at, last_error,
                    last_status_code, manual_replay_count, idempotency_key, is_duplicate,
                    created_at, updated_at
                FROM webhook_events_legacy;
            """)

            # Drop legacy table
            op.execute("DROP TABLE webhook_events_legacy;")

            # Recreate composite foreign key on delivery_attempts
            op.create_foreign_key(
                "fk_delivery_attempts_event",
                "delivery_attempts",
                "webhook_events",
                ["event_id", "event_created_at"],
                ["id", "created_at"],
                ondelete="CASCADE",
            )
        else:
            existing_fks = {
                fk.get("name") for fk in inspector.get_foreign_keys("delivery_attempts")
            }
            if "fk_delivery_attempts_event" not in existing_fks:
                op.create_foreign_key(
                    "fk_delivery_attempts_event",
                    "delivery_attempts",
                    "webhook_events",
                    ["event_id", "event_created_at"],
                    ["id", "created_at"],
                    ondelete="CASCADE",
                )


def downgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    if is_sqlite:
        with op.batch_alter_table("delivery_attempts") as batch_op:
            batch_op.drop_index("idx_delivery_attempts_event")
            batch_op.drop_column("event_created_at")
    else:
        op.drop_constraint("fk_delivery_attempts_event", "delivery_attempts", type_="foreignkey")
        op.drop_index("idx_delivery_attempts_event", "delivery_attempts")
        op.drop_column("delivery_attempts", "event_created_at")
