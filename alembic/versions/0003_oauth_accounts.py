"""Add OAuth accounts table and make user hashed_password nullable

Revision ID: 0003_oauth_accounts
Revises: 0002_two_factor_auth
Create Date: 2026-10-31 16:04:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0003_oauth_accounts"
down_revision: Union[str, None] = "0002_two_factor_auth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column("hashed_password", existing_type=sa.String(length=255), nullable=True)

    existing_tables = set(inspector.get_table_names())
    if "oauth_accounts" not in existing_tables:
        op.create_table(
            "oauth_accounts",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("provider", sa.String(length=32), nullable=False),
            sa.Column("provider_user_id", sa.String(length=255), nullable=False),
            sa.Column("provider_email", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_oauth_accounts_user_id", "oauth_accounts", ["user_id"])
        op.create_index("idx_provider_user_id", "oauth_accounts", ["provider", "provider_user_id"], unique=True)


def downgrade() -> None:
    op.drop_table("oauth_accounts")
    with op.batch_alter_table("users") as batch_op:
        batch_op.alter_column("hashed_password", existing_type=sa.String(length=255), nullable=False)
