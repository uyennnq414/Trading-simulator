"""Persist session-scoped simulated conditional orders."""

import sqlalchemy as sa
from alembic import op

revision = "0020_conditional_orders"
down_revision = "0019_analytics_snapshot_cursor_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_orders_symbol_sequence",
        "orders",
        ["symbol", "sequence_number"],
    )
    op.create_table(
        "conditional_orders",
        sa.Column("conditional_id", sa.Uuid(), nullable=False),
        sa.Column("simulation_session_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("condition_type", sa.String(length=24), nullable=False),
        sa.Column("trigger_price", sa.Text(), nullable=True),
        sa.Column("trailing_rate", sa.Text(), nullable=True),
        sa.Column("highest_price", sa.Text(), nullable=True),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("order_type", sa.String(length=16), nullable=False),
        sa.Column("limit_price", sa.Text(), nullable=False),
        sa.Column("market_data_source", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("oco_group_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_source_event_id", sa.String(length=128), nullable=True),
        sa.Column("triggered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source_event_id", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("oms_order_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("quantity > 0", name="ck_conditional_orders_quantity"),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'TRIGGERED', 'CANCELLED', 'EXPIRED', 'REJECTED')",
            name="ck_conditional_orders_status",
        ),
        sa.CheckConstraint(
            "condition_type IN ('STOP_LOSS', 'TAKE_PROFIT', 'TRAILING_STOP')",
            name="ck_conditional_orders_condition_type",
        ),
        sa.ForeignKeyConstraint(
            ["simulation_session_id"], ["simulation_sessions.simulation_session_id"]
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.ForeignKeyConstraint(["symbol"], ["securities.symbol"]),
        sa.ForeignKeyConstraint(["oms_order_id"], ["orders.order_id"]),
        sa.PrimaryKeyConstraint("conditional_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_conditional_order_idempotency"),
    )
    op.create_index(
        "ix_conditional_orders_session_symbol_status",
        "conditional_orders",
        ["simulation_session_id", "symbol", "status"],
    )
    op.create_index(
        "ix_conditional_orders_account_created",
        "conditional_orders",
        ["account_id", "created_at", "conditional_id"],
    )
    op.create_index(
        "ix_conditional_orders_oco_group",
        "conditional_orders",
        ["oco_group_id", "status"],
    )
    op.create_table(
        "conditional_order_event_receipts",
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("simulation_session_id", sa.Uuid(), nullable=False),
        sa.Column("market_data_source", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("source_event_id", sa.String(length=128), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("price", sa.Text(), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["simulation_session_id"], ["simulation_sessions.simulation_session_id"]
        ),
        sa.ForeignKeyConstraint(["symbol"], ["securities.symbol"]),
        sa.PrimaryKeyConstraint("receipt_id"),
        sa.UniqueConstraint(
            "simulation_session_id", "market_data_source", "symbol", "source_event_id",
            name="uq_conditional_market_event",
        ),
    )
    op.create_index(
        "ix_conditional_event_session_symbol_time",
        "conditional_order_event_receipts",
        ["simulation_session_id", "symbol", "observed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_conditional_event_session_symbol_time",
        table_name="conditional_order_event_receipts",
    )
    op.drop_table("conditional_order_event_receipts")
    op.drop_index("ix_conditional_orders_oco_group", table_name="conditional_orders")
    op.drop_index("ix_conditional_orders_account_created", table_name="conditional_orders")
    op.drop_index(
        "ix_conditional_orders_session_symbol_status", table_name="conditional_orders"
    )
    op.drop_table("conditional_orders")
    op.drop_index("ix_orders_symbol_sequence", table_name="orders")
