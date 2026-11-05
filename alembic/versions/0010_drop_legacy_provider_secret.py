"""Drop legacy plaintext provider_secret column from endpoints

Revision ID: 0010_drop_legacy_provider_secret
Revises: 0009_add_egress_proxy
Create Date: 2026-11-02 19:30:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0010_drop_legacy_provider_secret"
down_revision: Union[str, None] = "0009_add_egress_proxy"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("endpoints"):
        ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
        if "provider_secret" in ep_cols:
            # Backfill any unencrypted provider secrets into provider_secret_encrypted
            try:
                from app.services.crypto import encrypt_payload
                rows = bind.execute(
                    sa.text("SELECT id, provider_secret, provider_secret_encrypted FROM endpoints WHERE provider_secret IS NOT NULL")
                ).fetchall()
                for row in rows:
                    ep_id = row[0]
                    plain_secret = row[1]
                    encrypted_val = row[2]
                    if plain_secret and not encrypted_val:
                        cipher_blob = encrypt_payload(plain_secret.encode("utf-8"))
                        bind.execute(
                            sa.text("UPDATE endpoints SET provider_secret_encrypted = :cipher WHERE id = :id"),
                            {"cipher": cipher_blob, "id": ep_id},
                        )
            except Exception as exc:
                import logging
                logging.getLogger("alembic").critical(
                    f"Failed to encrypt legacy provider secrets during migration 0010: {exc}"
                )
                raise

            with op.batch_alter_table("endpoints") as batch_op:
                batch_op.drop_column("provider_secret")


def downgrade() -> None:
    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.add_column(
            sa.Column("provider_secret", sa.String(length=255), nullable=True)
        )
