"""Add performance indexes and the persisted event_type column.

Revision ID: 0018_perf_indexes_event_type
Revises: 0017_encrypt_signing_secret
Create Date: 2026-11-28 12:00:00.000000

Adds `webhook_events.event_type` so ingest persists the provider event type
and list queries skip repeated payload JSON parsing. Replaces the redundant
single-column `endpoint_id` and `status` indexes on `webhook_events` with
composite indexes that match real query shapes. Recreates `idx_worker_poll`
and `idx_schema_pending` as partial indexes on PostgreSQL only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018_perf_indexes_event_type"
down_revision: Union[str, None] = "0017_encrypt_signing_secret"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_indexes(bind, table_name: str) -> set:
    """Return the set of index names on a table, tolerating a missing table."""
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def _columns(bind, table_name: str) -> set:
    """Return the set of column names on a table, tolerating a missing table."""
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    """Add event_type, create composite indexes, and prune redundant ones."""
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    # 1. Persisted event type column.
    if "event_type" not in _columns(bind, "webhook_events"):
        column = sa.Column("event_type", sa.String(length=128), nullable=True)
        if is_pg:
            op.add_column("webhook_events", column)
        else:
            with op.batch_alter_table("webhook_events") as batch_op:
                batch_op.add_column(column)

    # 2. Composite indexes on webhook_events, created before the redundant
    # single-column indexes drop so no query runs without a usable index.
    events_indexes = _existing_indexes(bind, "webhook_events")
    if "idx_webhook_events_ep_created" not in events_indexes:
        op.create_index(
            "idx_webhook_events_ep_created",
            "webhook_events",
            ["endpoint_id", "created_at"],
        )
    if "idx_webhook_events_ep_status_created" not in events_indexes:
        op.create_index(
            "idx_webhook_events_ep_status_created",
            "webhook_events",
            ["endpoint_id", "status", "created_at"],
        )
    if is_pg:
        # Partial versions shrink the worker poll and schema-drift scans to
        # the rows those queries actually touch. SQLite keeps the full
        # indexes created by 0012 and 0014.
        op.execute("DROP INDEX IF EXISTS idx_worker_poll;")
        op.execute(
            "CREATE INDEX idx_worker_poll ON webhook_events "
            "(status, next_retry_at) "
            "WHERE status IN ('pending', 'retrying');"
        )
        op.execute("DROP INDEX IF EXISTS idx_schema_pending;")
        op.execute(
            "CREATE INDEX idx_schema_pending ON webhook_events "
            "(schema_analyzed_at, created_at) "
            "WHERE schema_analyzed_at IS NULL "
            "AND parent_event_id IS NULL "
            "AND is_duplicate = false;"
        )
    else:
        # SQLite keeps the non-partial indexes; 0012 and 0014 already
        # created them, so nothing to do here.
        pass

    # 3. Drop the single-column indexes the composites subsume. Guarded by
    # IF EXISTS on PostgreSQL and an inspector check on SQLite.
    if is_pg:
        op.execute("DROP INDEX IF EXISTS ix_webhook_events_endpoint_id;")
        op.execute("DROP INDEX IF EXISTS ix_webhook_events_status;")
    else:
        for idx_name in ("ix_webhook_events_endpoint_id", "ix_webhook_events_status"):
            if idx_name in events_indexes:
                op.drop_index(idx_name, table_name="webhook_events")

    # 4. Users: Stripe customer lookups during checkout and webhook handling.
    if "ix_users_stripe_customer_id" not in _existing_indexes(bind, "users"):
        op.create_index(
            "ix_users_stripe_customer_id",
            "users",
            ["stripe_customer_id"],
        )

    # 5. Email OTPs: atomic `UPDATE ... WHERE is_used=false` claim scans.
    if "idx_email_otps_code_purpose" not in _existing_indexes(bind, "email_otps"):
        op.create_index(
            "idx_email_otps_code_purpose",
            "email_otps",
            ["code_hash", "purpose", "is_used", "expires_at"],
        )

    # 6. Schema drifts: endpoint history ordered by detection time.
    drifts_indexes = _existing_indexes(bind, "payload_schema_drifts")
    if "idx_payload_schema_drifts_ep_detected" not in drifts_indexes:
        op.create_index(
            "idx_payload_schema_drifts_ep_detected",
            "payload_schema_drifts",
            ["endpoint_id", "detected_at"],
        )

    # 7. Delivery attempts: per-event success-rate lookups. PostgreSQL also
    # carries latency_ms in the index leaf via INCLUDE.
    attempts_indexes = _existing_indexes(bind, "delivery_attempts")
    if "idx_delivery_attempts_event_success" not in attempts_indexes:
        if is_pg:
            op.execute(
                "CREATE INDEX idx_delivery_attempts_event_success "
                "ON delivery_attempts (event_id, event_created_at, is_success) "
                "INCLUDE (latency_ms);"
            )
        else:
            op.create_index(
                "idx_delivery_attempts_event_success",
                "delivery_attempts",
                ["event_id", "event_created_at", "is_success"],
            )


def downgrade() -> None:
    """Remove the new indexes, column, and restore the replaced indexes."""
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    # Restore the single-column indexes dropped in upgrade.
    if "ix_webhook_events_endpoint_id" not in _existing_indexes(bind, "webhook_events"):
        op.create_index(
            "ix_webhook_events_endpoint_id",
            "webhook_events",
            ["endpoint_id"],
        )
    if "ix_webhook_events_status" not in _existing_indexes(bind, "webhook_events"):
        op.create_index("ix_webhook_events_status", "webhook_events", ["status"])

    # Restore the non-partial worker poll and schema_pending indexes on PostgreSQL.
    if is_pg:
        op.execute("DROP INDEX IF EXISTS idx_worker_poll;")
        op.execute(
            "CREATE INDEX idx_worker_poll ON webhook_events "
            "(status, next_retry_at);"
        )
        op.execute("DROP INDEX IF EXISTS idx_schema_pending;")
        op.execute(
            "CREATE INDEX idx_schema_pending ON webhook_events "
            "(schema_analyzed_at, created_at);"
        )

    if "idx_delivery_attempts_event_success" in _existing_indexes(bind, "delivery_attempts"):
        op.drop_index(
            "idx_delivery_attempts_event_success",
            table_name="delivery_attempts",
        )
    if "idx_payload_schema_drifts_ep_detected" in _existing_indexes(bind, "payload_schema_drifts"):
        op.drop_index(
            "idx_payload_schema_drifts_ep_detected",
            table_name="payload_schema_drifts",
        )
    if "idx_email_otps_code_purpose" in _existing_indexes(bind, "email_otps"):
        op.drop_index("idx_email_otps_code_purpose", table_name="email_otps")
    if "ix_users_stripe_customer_id" in _existing_indexes(bind, "users"):
        op.drop_index("ix_users_stripe_customer_id", table_name="users")
    for idx_name in ("idx_webhook_events_ep_status_created", "idx_webhook_events_ep_created"):
        if idx_name in _existing_indexes(bind, "webhook_events"):
            op.drop_index(idx_name, table_name="webhook_events")

    if "event_type" in _columns(bind, "webhook_events"):
        if is_pg:
            op.drop_column("webhook_events", "event_type")
        else:
            with op.batch_alter_table("webhook_events") as batch_op:
                batch_op.drop_column("event_type")
