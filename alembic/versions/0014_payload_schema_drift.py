"""Add payload schema drift detection tables and columns.

Revision ID: 0014_payload_schema_drift
Revises: 0013_rotate_legacy_signing_secrets
Create Date: 2026-11-07 23:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0014_payload_schema_drift"
down_revision: Union[str, None] = "0013_rotate_legacy_signing_secrets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    # 1. Add schema_analyzed_at column to webhook_events
    if is_sqlite:
        with op.batch_alter_table("webhook_events") as batch_op:
            batch_op.add_column(
                sa.Column("schema_analyzed_at", sa.DateTime(timezone=True), nullable=True)
            )
    else:
        op.add_column(
            "webhook_events",
            sa.Column("schema_analyzed_at", sa.DateTime(timezone=True), nullable=True),
        )

    # 2. Create index on (schema_analyzed_at, created_at)
    op.create_index(
        "idx_schema_pending",
        "webhook_events",
        ["schema_analyzed_at", "created_at"],
    )

    # 3. Create payload_schema_fields table
    op.create_table(
        "payload_schema_fields",
        sa.Column("endpoint_id", sa.String(36), nullable=False),
        sa.Column("field_path", sa.String(512), nullable=False),
        sa.Column("types", sa.String(64), nullable=False),
        sa.Column("is_baseline", sa.Boolean(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seen_count", sa.Integer(), nullable=False),
        sa.Column("missing_streak", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["endpoint_id"], ["endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("endpoint_id", "field_path"),
    )

    # 4. Create payload_schema_drifts table
    op.create_table(
        "payload_schema_drifts",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("endpoint_id", sa.String(36), nullable=False),
        sa.Column("event_id", sa.String(36), nullable=False),
        sa.Column("change_type", sa.String(32), nullable=False),
        sa.Column("field_path", sa.String(512), nullable=False),
        sa.Column("previous_types", sa.String(64), nullable=True),
        sa.Column("current_types", sa.String(64), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )

    # 5. Create indexes on payload_schema_drifts
    op.create_index(
        "ix_payload_schema_drifts_endpoint_id",
        "payload_schema_drifts",
        ["endpoint_id"],
    )
    op.create_index(
        "ix_payload_schema_drifts_detected_at",
        "payload_schema_drifts",
        ["detected_at"],
    )
    op.create_index(
        "idx_payload_schema_drifts_cooldown",
        "payload_schema_drifts",
        ["endpoint_id", "field_path", "change_type", "detected_at"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    # 1. Drop drift indexes and table
    op.drop_index("idx_payload_schema_drifts_cooldown", table_name="payload_schema_drifts")
    op.drop_index("ix_payload_schema_drifts_detected_at", table_name="payload_schema_drifts")
    op.drop_index("ix_payload_schema_drifts_endpoint_id", table_name="payload_schema_drifts")
    op.drop_table("payload_schema_drifts")

    # 2. Drop fields table
    op.drop_table("payload_schema_fields")

    # 3. Drop pending index
    op.drop_index("idx_schema_pending", table_name="webhook_events")

    # 4. Drop schema_analyzed_at column
    if is_sqlite:
        with op.batch_alter_table("webhook_events") as batch_op:
            batch_op.drop_column("schema_analyzed_at")
    else:
        op.drop_column("webhook_events", "schema_analyzed_at")
