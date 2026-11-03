"""Add totp_last_used_step to users

Revision ID: 0011_add_totp_last_used_step
Revises: 0010_drop_legacy_provider_secret
Create Date: 2026-11-02 19:35:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0011_add_totp_last_used_step"
down_revision: Union[str, None] = "0010_drop_legacy_provider_secret"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "totp_last_used_step" not in user_cols:
            batch_op.add_column(sa.Column("totp_last_used_step", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("totp_last_used_step")
