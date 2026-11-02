"""Add mTLS client certificate and private key columns to endpoints and destinations

Revision ID: 0005_mtls_client_certificates
Revises: 0004_auth_security_hardening
Create Date: 2026-11-01 19:20:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0005_mtls_client_certificates"
down_revision: Union[str, None] = "0004_auth_security_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Update endpoints table
    ep_cols = {col["name"] for col in inspector.get_columns("endpoints")}
    with op.batch_alter_table("endpoints") as batch_op:
        if "mtls_enabled" not in ep_cols:
            batch_op.add_column(sa.Column("mtls_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "mtls_certificate_pem" not in ep_cols:
            batch_op.add_column(sa.Column("mtls_certificate_pem", sa.Text(), nullable=True))
        if "mtls_private_key_encrypted" not in ep_cols:
            batch_op.add_column(sa.Column("mtls_private_key_encrypted", sa.LargeBinary(), nullable=True))
        if "mtls_ca_cert_pem" not in ep_cols:
            batch_op.add_column(sa.Column("mtls_ca_cert_pem", sa.Text(), nullable=True))

    # 2. Update endpoint_destinations table
    if inspector.has_table("endpoint_destinations"):
        dst_cols = {col["name"] for col in inspector.get_columns("endpoint_destinations")}
        with op.batch_alter_table("endpoint_destinations") as batch_op:
            if "mtls_enabled" not in dst_cols:
                batch_op.add_column(sa.Column("mtls_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
            if "mtls_certificate_pem" not in dst_cols:
                batch_op.add_column(sa.Column("mtls_certificate_pem", sa.Text(), nullable=True))
            if "mtls_private_key_encrypted" not in dst_cols:
                batch_op.add_column(sa.Column("mtls_private_key_encrypted", sa.LargeBinary(), nullable=True))
            if "mtls_ca_cert_pem" not in dst_cols:
                batch_op.add_column(sa.Column("mtls_ca_cert_pem", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("endpoint_destinations"):
        with op.batch_alter_table("endpoint_destinations") as batch_op:
            batch_op.drop_column("mtls_ca_cert_pem")
            batch_op.drop_column("mtls_private_key_encrypted")
            batch_op.drop_column("mtls_certificate_pem")
            batch_op.drop_column("mtls_enabled")

    with op.batch_alter_table("endpoints") as batch_op:
        batch_op.drop_column("mtls_ca_cert_pem")
        batch_op.drop_column("mtls_private_key_encrypted")
        batch_op.drop_column("mtls_certificate_pem")
        batch_op.drop_column("mtls_enabled")
