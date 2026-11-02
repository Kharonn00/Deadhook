"""Add egress_proxy_url_encrypted to endpoints

Revision ID: 0009_add_egress_proxy
Revises: 0008_separate_signing_secret
Create Date: 2026-11-02 18:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0009_add_egress_proxy"
down_revision: Union[str, None] = "0008_separate_signing_secret"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("endpoints"):
        ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
        with op.batch_alter_table("endpoints") as batch_op:
            if "egress_proxy_url_encrypted" not in ep_cols:
                batch_op.add_column(
                    sa.Column("egress_proxy_url_encrypted", sa.Text(), nullable=True)
                )


def downgrade() -> None:
    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.drop_column("egress_proxy_url_encrypted")
