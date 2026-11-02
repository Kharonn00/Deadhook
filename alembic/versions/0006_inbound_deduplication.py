"""Add inbound deduplication and idempotency columns to endpoints and webhook_events

Revision ID: 0006_inbound_deduplication
Revises: 0005_mtls_client_certificates
Create Date: 2026-11-01 19:48:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0006_inbound_deduplication"
down_revision: Union[str, None] = "0005_mtls_client_certificates"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Update endpoints table
    ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
    with op.batch_alter_table("endpoints") as batch_op:
        if "deduplication_enabled" not in ep_cols:
            batch_op.add_column(
                sa.Column("deduplication_enabled", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "deduplication_window_sec" not in ep_cols:
            batch_op.add_column(
                sa.Column("deduplication_window_sec", sa.Integer(), nullable=False, server_default="300")
            )
        if "deduplication_header" not in ep_cols:
            batch_op.add_column(sa.Column("deduplication_header", sa.String(length=100), nullable=True))
        if "deduplication_json_path" not in ep_cols:
            batch_op.add_column(sa.Column("deduplication_json_path", sa.String(length=255), nullable=True))
        if "deduplication_use_payload_hash" not in ep_cols:
            batch_op.add_column(
                sa.Column("deduplication_use_payload_hash", sa.Boolean(), nullable=False, server_default=sa.false())
            )

    # 2. Update webhook_events table
    if inspector.has_table("webhook_events"):
        evt_cols = {col["name"] for col in inspector.get_columns("webhook_events")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("webhook_events")}
        with op.batch_alter_table("webhook_events") as batch_op:
            if "idempotency_key" not in evt_cols:
                batch_op.add_column(sa.Column("idempotency_key", sa.String(length=255), nullable=True))
            if "is_duplicate" not in evt_cols:
                batch_op.add_column(
                    sa.Column("is_duplicate", sa.Boolean(), nullable=False, server_default=sa.false())
                )
            if "ix_webhook_events_idempotency_key" not in existing_indexes:
                batch_op.create_index("ix_webhook_events_idempotency_key", ["idempotency_key"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("webhook_events"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("webhook_events")}
        with op.batch_alter_table("webhook_events") as batch_op:
            if "ix_webhook_events_idempotency_key" in existing_indexes:
                batch_op.drop_index("ix_webhook_events_idempotency_key")
            batch_op.drop_column("is_duplicate")
            batch_op.drop_column("idempotency_key")

    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.drop_column("deduplication_use_payload_hash")
        batch_op.drop_column("deduplication_json_path")
        batch_op.drop_column("deduplication_header")
        batch_op.drop_column("deduplication_window_sec")
        batch_op.drop_column("deduplication_enabled")
