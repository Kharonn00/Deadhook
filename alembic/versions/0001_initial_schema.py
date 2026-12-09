"""Initial schema baseline

Revision ID: 0001_initial_schema
Revises: 
Create Date: 2026-10-31 15:45:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. users table
    if "users" not in existing_tables:
        op.create_table(
            "users",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("hashed_password", sa.String(length=255), nullable=False),
            sa.Column("full_name", sa.String(length=100), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("plan", sa.String(length=32), nullable=False, server_default="free"),
            sa.Column("stripe_customer_id", sa.String(length=100), nullable=True),
            sa.Column("stripe_subscription_id", sa.String(length=100), nullable=True),
            sa.Column("subscription_status", sa.String(length=50), nullable=False, server_default="active"),
            sa.Column("session_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_users_email", "users", ["email"], unique=True)

    # 2. api_keys table
    if "api_keys" not in existing_tables:
        op.create_table(
            "api_keys",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("key_hash", sa.String(length=64), nullable=False),
            sa.Column("key_prefix", sa.String(length=16), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_api_keys_user_id", "api_keys", ["user_id"])
        op.create_index("ix_api_keys_key_hash", "api_keys", ["key_hash"], unique=True)

    # 3. endpoints table
    if "endpoints" not in existing_tables:
        op.create_table(
            "endpoints",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("slug", sa.String(length=100), nullable=False),
            sa.Column("target_url", sa.String(length=2048), nullable=False),
            sa.Column("secret_token", sa.String(length=64), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("timeout_sec", sa.Float(), nullable=False, server_default="10.0"),
            sa.Column("rate_limit_per_minute", sa.Integer(), nullable=False, server_default="60"),
            sa.Column("rate_limit_burst", sa.Integer(), nullable=False, server_default="10"),
            sa.Column("provider", sa.String(length=32), nullable=False, server_default="generic"),
            sa.Column("provider_secret_encrypted", sa.LargeBinary(), nullable=True),
            sa.Column("filter_events_include", sa.Text(), nullable=True),
            sa.Column("filter_events_exclude", sa.Text(), nullable=True),
            sa.Column("retention_days_delivered", sa.Integer(), nullable=True),
            sa.Column("retention_days_dead_letter", sa.Integer(), nullable=True),
            sa.Column("archive_cold_storage", sa.Boolean(), nullable=True),
            sa.Column("custom_headers_encrypted", sa.LargeBinary(), nullable=True),
            sa.Column("transformation_rules", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_endpoints_user_id", "endpoints", ["user_id"])
        op.create_index("ix_endpoints_slug", "endpoints", ["slug"], unique=True)
        op.create_index("ix_endpoints_secret_token", "endpoints", ["secret_token"], unique=True)

    # 4. endpoint_destinations table
    if "endpoint_destinations" not in existing_tables:
        op.create_table(
            "endpoint_destinations",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("endpoint_id", sa.String(length=36), sa.ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("target_url", sa.String(length=2048), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("custom_headers_encrypted", sa.LargeBinary(), nullable=True),
            sa.Column("transformation_rules", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_endpoint_destinations_endpoint_id", "endpoint_destinations", ["endpoint_id"])

    # 5. webhook_events table
    if "webhook_events" not in existing_tables:
        status_enum = sa.Enum("pending", "delivered", "retrying", "dead_letter", "manually_resolved", "filtered", name="eventstatus")
        op.create_table(
            "webhook_events",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("endpoint_id", sa.String(length=36), sa.ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False),
            sa.Column("destination_id", sa.String(length=36), sa.ForeignKey("endpoint_destinations.id", ondelete="SET NULL"), nullable=True),
            sa.Column("destination_name", sa.String(length=100), nullable=True),
            sa.Column("parent_event_id", sa.String(length=36), sa.ForeignKey("webhook_events.id", ondelete="CASCADE"), nullable=True),
            sa.Column("http_method", sa.String(length=10), nullable=False, server_default="POST"),
            sa.Column("headers", sa.JSON(), nullable=False),
            sa.Column("raw_payload", sa.LargeBinary(), nullable=False),
            sa.Column("content_type", sa.String(length=255), nullable=True),
            sa.Column("query_params", sa.JSON(), nullable=False),
            sa.Column("source_ip", sa.String(length=45), nullable=True),
            sa.Column("status", status_enum, nullable=False, server_default="pending"),
            sa.Column("attempts_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("last_status_code", sa.Integer(), nullable=True),
            sa.Column("manual_replay_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_webhook_events_endpoint_id", "webhook_events", ["endpoint_id"])
        op.create_index("ix_webhook_events_destination_id", "webhook_events", ["destination_id"])
        op.create_index("ix_webhook_events_parent_event_id", "webhook_events", ["parent_event_id"])
        op.create_index("ix_webhook_events_status", "webhook_events", ["status"])
        op.create_index("ix_webhook_events_next_retry_at", "webhook_events", ["next_retry_at"])
        op.create_index("ix_webhook_events_created_at", "webhook_events", ["created_at"])
        op.create_index("idx_worker_poll", "webhook_events", ["status", "next_retry_at"])
        op.create_index("idx_retention_sweep", "webhook_events", ["status", "created_at"])

    # 6. delivery_attempts table
    if "delivery_attempts" not in existing_tables:
        op.create_table(
            "delivery_attempts",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("event_id", sa.String(length=36), sa.ForeignKey("webhook_events.id", ondelete="CASCADE"), nullable=False),
            sa.Column("attempt_number", sa.Integer(), nullable=False),
            sa.Column("target_url", sa.String(length=2048), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("latency_ms", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("response_status_code", sa.Integer(), nullable=True),
            sa.Column("response_headers", sa.JSON(), nullable=True),
            sa.Column("response_body", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("is_success", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_manual_replay", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        op.create_index("ix_delivery_attempts_event_id", "delivery_attempts", ["event_id"])


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_table("delivery_attempts")
    op.drop_table("webhook_events")
    op.drop_table("endpoint_destinations")
    op.drop_table("endpoints")
    op.drop_table("api_keys")
    op.drop_table("users")
    if bind.dialect.name == "postgresql":
        op.execute("DROP TYPE IF EXISTS eventstatus;")
