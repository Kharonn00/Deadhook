"""Add Two-Factor Authentication and Email OTP support

Revision ID: 0002_two_factor_auth
Revises: 0001_initial_schema
Create Date: 2026-10-31 15:50:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0002_two_factor_auth"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "is_totp_enabled" not in user_cols:
            batch_op.add_column(sa.Column("is_totp_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "totp_secret_encrypted" not in user_cols:
            batch_op.add_column(sa.Column("totp_secret_encrypted", sa.LargeBinary(), nullable=True))
        if "backup_codes_encrypted" not in user_cols:
            batch_op.add_column(sa.Column("backup_codes_encrypted", sa.LargeBinary(), nullable=True))

    existing_tables = set(inspector.get_table_names())
    if "email_otps" not in existing_tables:
        op.create_table(
            "email_otps",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("code_hash", sa.String(length=64), nullable=False),
            sa.Column("attempts_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("purpose", sa.String(length=32), nullable=False, server_default="login"),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("is_used", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_email_otps_user_id", "email_otps", ["user_id"])
        op.create_index("ix_email_otps_email", "email_otps", ["email"])
        op.create_index("ix_email_otps_expires_at", "email_otps", ["expires_at"])


def downgrade() -> None:
    op.drop_table("email_otps")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("backup_codes_encrypted")
        batch_op.drop_column("totp_secret_encrypted")
        batch_op.drop_column("is_totp_enabled")
