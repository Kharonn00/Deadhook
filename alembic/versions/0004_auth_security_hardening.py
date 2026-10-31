"""Add email_verified and pending 2FA secret columns to users

Revision ID: 0004_auth_security_hardening
Revises: 0003_oauth_accounts
Create Date: 2026-10-31 16:50:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0004_auth_security_hardening"
down_revision: Union[str, None] = "0003_oauth_accounts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "email_verified" not in user_cols:
            batch_op.add_column(sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "totp_secret_pending_encrypted" not in user_cols:
            batch_op.add_column(sa.Column("totp_secret_pending_encrypted", sa.LargeBinary(), nullable=True))
        if "backup_codes_pending_encrypted" not in user_cols:
            batch_op.add_column(sa.Column("backup_codes_pending_encrypted", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("backup_codes_pending_encrypted")
        batch_op.drop_column("totp_secret_pending_encrypted")
        batch_op.drop_column("email_verified")
