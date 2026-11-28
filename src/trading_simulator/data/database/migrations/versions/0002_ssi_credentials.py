"""Add encrypted SSI credential storage.

Revision ID: 0002_ssi_credentials
Revises: 0001_foundation
"""
import sqlalchemy as sa
from alembic import op

revision = "0002_ssi_credentials"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ssi_credentials",
        sa.Column("credential_id", sa.String(length=16), nullable=False),
        sa.Column("consumer_id_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("consumer_secret_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("private_key_path_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("credential_id"),
    )


def downgrade() -> None:
    op.drop_table("ssi_credentials")
