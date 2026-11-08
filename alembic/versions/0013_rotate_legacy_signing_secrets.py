"""Rotate legacy signing secrets that equal the ingest token.

Migration 0008 backfilled ``signing_secret = secret_token`` for every endpoint
that existed at that time. The ingest token travels in the request path, so it
is not a delivery-signing secret. This revision gives each such endpoint a
fresh 32-byte secret. Tenants must read the new value from the endpoint view
before their consumer verifies the next delivery.

Revision ID: 0013_rotate_legacy_signing_secrets
Revises: 0012_partition_webhook_events
"""

import secrets
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0013_rotate_legacy_signing_secrets"
down_revision: Union[str, None] = "0012_partition_webhook_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Replace a NULL or ingest-token signing secret with a random secret."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id FROM endpoints "
            "WHERE signing_secret IS NULL OR signing_secret = secret_token"
        )
    ).fetchall()
    for (endpoint_id,) in rows:
        conn.execute(
            sa.text("UPDATE endpoints SET signing_secret = :secret WHERE id = :id"),
            {"secret": secrets.token_hex(32), "id": endpoint_id},
        )


def downgrade() -> None:
    """No-op. The old value was the public ingest token; do not restore it."""
    pass
