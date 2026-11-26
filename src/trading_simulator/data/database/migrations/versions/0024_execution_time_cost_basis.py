"""Track whether an obligation's moving average cost was booked at execution."""

import sqlalchemy as sa
from alembic import op


revision = "0024_execution_time_cost_basis"
down_revision = "0023_eod_corrections_and_close_confirmation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "settlement_obligations",
        sa.Column(
            "cost_basis_recorded_at_execution",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("settlement_obligations", recreate="always") as batch:
        batch.drop_column("cost_basis_recorded_at_execution")
