"""Display-only order view state and order-notification read/dismiss state."""

import sqlalchemy as sa
from alembic import op

revision = "0030_order_view_notification_state"
down_revision = "0029_scoped_liquidity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_view_states",
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.order_id"), primary_key=True),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("simulation_accounts.account_id"), nullable=False),
        sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_order_view_states_account_hidden", "order_view_states", ["account_id", "hidden_at"])
    op.create_table(
        "notification_states",
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("simulation_accounts.account_id"), primary_key=True),
        sa.Column("source", sa.String(32), primary_key=True),
        sa.Column("notification_key", sa.String(160), primary_key=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_notification_states_account_source", "notification_states", ["account_id", "source"])


def downgrade() -> None:
    op.drop_index("ix_notification_states_account_source", table_name="notification_states")
    op.drop_table("notification_states")
    op.drop_index("ix_order_view_states_account_hidden", table_name="order_view_states")
    op.drop_table("order_view_states")
