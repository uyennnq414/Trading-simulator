"""Add GTC/GTD expiry fields to conditional orders."""

import sqlalchemy as sa
from alembic import op

revision = "0021_conditional_order_expiry"
down_revision = "0020_conditional_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conditional_orders",
        sa.Column("time_in_force", sa.String(length=3), nullable=False, server_default="GTC"),
    )
    op.add_column(
        "conditional_orders",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    with op.batch_alter_table("conditional_orders") as batch:
        batch.create_check_constraint(
            "ck_conditional_orders_time_in_force",
            "time_in_force IN ('GTC', 'GTD')",
        )
        batch.create_index(
            "ix_conditional_orders_expiry",
            ["simulation_session_id", "account_id", "status", "time_in_force", "expires_at"],
        )
        batch.create_check_constraint(
            "ck_conditional_orders_expiry",
            "(time_in_force = 'GTC' AND expires_at IS NULL) OR "
            "(time_in_force = 'GTD' AND expires_at IS NOT NULL)",
        )


def downgrade() -> None:
    with op.batch_alter_table("conditional_orders") as batch:
        batch.drop_index("ix_conditional_orders_expiry")
        batch.drop_constraint("ck_conditional_orders_expiry", type_="check")
        batch.drop_constraint("ck_conditional_orders_time_in_force", type_="check")
        batch.drop_column("expires_at")
        batch.drop_column("time_in_force")
