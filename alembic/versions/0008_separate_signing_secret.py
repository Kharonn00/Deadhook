"""Separate outbound signing secret from ingest secret token

Revision ID: 0008_separate_signing_secret
Revises: 0007_repair_schema_drift
Create Date: 2026-11-01 20:55:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0008_separate_signing_secret"
down_revision: Union[str, None] = "0007_repair_schema_drift"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("endpoints"):
        ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
        with op.batch_alter_table("endpoints") as batch_op:
            if "signing_secret" not in ep_cols:
                batch_op.add_column(
                    sa.Column("signing_secret", sa.String(length=64), nullable=True)
                )

        # Backfill existing endpoints so existing signature verification remains valid
        op.execute(
            "UPDATE endpoints SET signing_secret = secret_token WHERE signing_secret IS NULL"
        )


def downgrade() -> None:
    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.drop_column("signing_secret")
