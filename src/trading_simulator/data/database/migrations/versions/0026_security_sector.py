"""Add optional security sector classification for Analytics attribution."""

import sqlalchemy as sa
from alembic import op

revision = "0026_security_sector"
down_revision = "0025_execution_accounting_position_episodes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("securities", sa.Column("sector_code", sa.String(32), nullable=True))
    op.add_column("securities", sa.Column("sector_name", sa.String(128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("securities", recreate="always") as batch:
        batch.drop_column("sector_name")
        batch.drop_column("sector_code")
