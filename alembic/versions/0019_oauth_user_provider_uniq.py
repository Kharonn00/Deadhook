"""Enforce unique (user_id, provider) on oauth_accounts and restore SQLite attempt index.

Revision ID: 0019_oauth_user_provider_uniq
Revises: 0018_perf_indexes_event_type
Create Date: 2026-12-09
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0019_oauth_user_provider_uniq"
down_revision: Union[str, None] = "0018_perf_indexes_event_type"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("oauth_accounts"):
        # Deduplicate any legacy rows sharing (user_id, provider), keeping earliest.
        op.execute(
            sa.text(
                "DELETE FROM oauth_accounts WHERE id IN ("
                "  SELECT a.id FROM oauth_accounts a "
                "  JOIN oauth_accounts b "
                "    ON a.user_id = b.user_id AND a.provider = b.provider "
                "   AND (a.created_at > b.created_at OR (a.created_at = b.created_at AND a.id > b.id))"
                ")"
            )
        )
        existing_oa_indexes = {
            idx["name"] for idx in inspector.get_indexes("oauth_accounts")
        }
        if "idx_oauth_user_provider" not in existing_oa_indexes:
            op.create_index(
                "idx_oauth_user_provider",
                "oauth_accounts",
                ["user_id", "provider"],
                unique=True,
            )

    if bind.dialect.name == "sqlite" and inspector.has_table("delivery_attempts"):
        existing_da_indexes = {
            idx["name"] for idx in inspector.get_indexes("delivery_attempts")
        }
        if "ix_delivery_attempts_event_created_at" not in existing_da_indexes:
            op.create_index(
                "ix_delivery_attempts_event_created_at",
                "delivery_attempts",
                ["event_created_at"],
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if bind.dialect.name == "sqlite" and inspector.has_table("delivery_attempts"):
        existing_da_indexes = {
            idx["name"] for idx in inspector.get_indexes("delivery_attempts")
        }
        if "ix_delivery_attempts_event_created_at" in existing_da_indexes:
            op.drop_index("ix_delivery_attempts_event_created_at", "delivery_attempts")

    if inspector.has_table("oauth_accounts"):
        existing_oa_indexes = {
            idx["name"] for idx in inspector.get_indexes("oauth_accounts")
        }
        if "idx_oauth_user_provider" in existing_oa_indexes:
            op.drop_index("idx_oauth_user_provider", "oauth_accounts")
