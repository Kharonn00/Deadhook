"""Encrypt Endpoint.signing_secret at rest with AES-256-GCM.

Revision ID: 0017_encrypt_signing_secret
Revises: 0016_restore_pg_fk_indexes
Create Date: 2026-11-28 11:10:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017_encrypt_signing_secret"
down_revision: Union[str, None] = "0016_restore_pg_fk_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add signing_secret_encrypted and encrypt existing plaintext values."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("endpoints"):
        return

    ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
    if "signing_secret_encrypted" not in ep_cols:
        op.add_column(
            "endpoints",
            sa.Column("signing_secret_encrypted", sa.LargeBinary(), nullable=True),
        )

    from app.services.crypto import encrypt_payload

    rows = bind.execute(
        sa.text(
            "SELECT id, signing_secret FROM endpoints "
            "WHERE signing_secret IS NOT NULL AND signing_secret_encrypted IS NULL"
        )
    ).fetchall()
    for ep_id, plain_secret in rows:
        if not plain_secret:
            continue
        cipher_blob = encrypt_payload(plain_secret.encode("utf-8"))
        bind.execute(
            sa.text(
                "UPDATE endpoints "
                "SET signing_secret_encrypted = :cipher, signing_secret = NULL "
                "WHERE id = :id"
            ),
            {"cipher": cipher_blob, "id": ep_id},
        )


def downgrade() -> None:
    """Decrypt signing_secret_encrypted back into signing_secret and drop column."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("endpoints"):
        return

    ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
    if "signing_secret_encrypted" not in ep_cols:
        return

    from app.services.crypto import decrypt_payload

    rows = bind.execute(
        sa.text(
            "SELECT id, signing_secret_encrypted FROM endpoints "
            "WHERE signing_secret_encrypted IS NOT NULL AND signing_secret IS NULL"
        )
    ).fetchall()
    for ep_id, cipher_blob in rows:
        if not cipher_blob:
            continue
        plain_secret = decrypt_payload(cipher_blob).decode("utf-8")[:64]
        bind.execute(
            sa.text("UPDATE endpoints SET signing_secret = :secret WHERE id = :id"),
            {"secret": plain_secret, "id": ep_id},
        )

    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.drop_column("signing_secret_encrypted")
