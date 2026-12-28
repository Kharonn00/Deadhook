"""Add last_replayed_at to webhook_events

Revision ID: 0021_last_replayed_at
Revises: 0020_user_terms_acceptance
Create Date: 2026-12-27 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0021_last_replayed_at"
down_revision: Union[str, None] = "0020_user_terms_acceptance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("webhook_events"):
        return
    event_cols = {col["name"] for col in inspector.get_columns("webhook_events")}
    if "last_replayed_at" in event_cols:
        return
    with op.batch_alter_table("webhook_events") as batch_op:
        batch_op.add_column(
            sa.Column("last_replayed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("webhook_events"):
        return
    event_cols = {col["name"] for col in inspector.get_columns("webhook_events")}
    if "last_replayed_at" not in event_cols:
        return
    with op.batch_alter_table("webhook_events") as batch_op:
        batch_op.drop_column("last_replayed_at")
