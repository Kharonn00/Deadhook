"""Repair schema drift for users, endpoints, and webhook_events

Revision ID: 0007_repair_schema_drift
Revises: 0006_inbound_deduplication
Create Date: 2026-11-01 20:45:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0007_repair_schema_drift"
down_revision: Union[str, None] = "0006_inbound_deduplication"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Update users table: session_version
    if inspector.has_table("users"):
        user_cols = {col["name"] for col in inspector.get_columns("users")}
        with op.batch_alter_table("users") as batch_op:
            if "session_version" not in user_cols:
                batch_op.add_column(
                    sa.Column("session_version", sa.Integer(), nullable=False, server_default="1")
                )

    # 2. Update endpoints table: retention, encrypted secrets, custom headers, and transformations
    if inspector.has_table("endpoints"):
        ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
        with op.batch_alter_table("endpoints") as batch_op:
            if "retention_days_delivered" not in ep_cols:
                batch_op.add_column(sa.Column("retention_days_delivered", sa.Integer(), nullable=True))
            if "retention_days_dead_letter" not in ep_cols:
                batch_op.add_column(sa.Column("retention_days_dead_letter", sa.Integer(), nullable=True))
            if "archive_cold_storage" not in ep_cols:
                batch_op.add_column(sa.Column("archive_cold_storage", sa.Boolean(), nullable=True))
            if "custom_headers_encrypted" not in ep_cols:
                batch_op.add_column(sa.Column("custom_headers_encrypted", sa.LargeBinary(), nullable=True))
            if "transformation_rules" not in ep_cols:
                batch_op.add_column(sa.Column("transformation_rules", sa.Text(), nullable=True))
            if "provider_secret_encrypted" not in ep_cols:
                batch_op.add_column(sa.Column("provider_secret_encrypted", sa.LargeBinary(), nullable=True))

    # 3. Update webhook_events table: destination routing and parent lineage
    if inspector.has_table("webhook_events"):
        evt_cols = {col["name"] for col in inspector.get_columns("webhook_events")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("webhook_events")}
        with op.batch_alter_table("webhook_events") as batch_op:
            if "destination_id" not in evt_cols:
                batch_op.add_column(
                    sa.Column(
                        "destination_id",
                        sa.String(length=36),
                        sa.ForeignKey(
                            "endpoint_destinations.id",
                            name="fk_webhook_events_destination_id",
                            ondelete="SET NULL",
                        ),
                        nullable=True,
                    )
                )
            if "destination_name" not in evt_cols:
                batch_op.add_column(sa.Column("destination_name", sa.String(length=100), nullable=True))
            if "parent_event_id" not in evt_cols:
                batch_op.add_column(
                    sa.Column(
                        "parent_event_id",
                        sa.String(length=36),
                        sa.ForeignKey(
                            "webhook_events.id",
                            name="fk_webhook_events_parent_event_id",
                            ondelete="CASCADE",
                        ),
                        nullable=True,
                    )
                )
            if "ix_webhook_events_destination_id" not in existing_indexes:
                batch_op.create_index("ix_webhook_events_destination_id", ["destination_id"])
            if "ix_webhook_events_parent_event_id" not in existing_indexes:
                batch_op.create_index("ix_webhook_events_parent_event_id", ["parent_event_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("webhook_events"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("webhook_events")}
        with op.batch_alter_table("webhook_events") as batch_op:
            if "ix_webhook_events_parent_event_id" in existing_indexes:
                batch_op.drop_index("ix_webhook_events_parent_event_id")
            if "ix_webhook_events_destination_id" in existing_indexes:
                batch_op.drop_index("ix_webhook_events_destination_id")
            batch_op.drop_column("parent_event_id")
            batch_op.drop_column("destination_name")
            batch_op.drop_column("destination_id")

    if inspector.has_table("endpoints"):
        with op.batch_alter_table("endpoints") as batch_op:
            batch_op.drop_column("provider_secret_encrypted")
            batch_op.drop_column("transformation_rules")
            batch_op.drop_column("custom_headers_encrypted")
            batch_op.drop_column("archive_cold_storage")
            batch_op.drop_column("retention_days_dead_letter")
            batch_op.drop_column("retention_days_delivered")

    if inspector.has_table("users"):
        with op.batch_alter_table("users") as batch_op:
            batch_op.drop_column("session_version")
