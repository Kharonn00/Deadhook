"""Add terms_accepted_at and terms_version columns to users

Revision ID: 0020_user_terms_acceptance
Revises: 0019_oauth_user_provider_uniq
Create Date: 2026-12-13 11:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0020_user_terms_acceptance"
down_revision: Union[str, None] = "0019_oauth_user_provider_uniq"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("users"):
        return
    user_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "terms_accepted_at" not in user_cols:
            batch_op.add_column(
                sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True)
            )
        if "terms_version" not in user_cols:
            batch_op.add_column(
                sa.Column("terms_version", sa.String(length=32), nullable=True)
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("users"):
        return
    user_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "terms_version" in user_cols:
            batch_op.drop_column("terms_version")
        if "terms_accepted_at" in user_cols:
            batch_op.drop_column("terms_accepted_at")
