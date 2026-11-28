"""Add order-level reservations and indexed portfolio valuation snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0014_portfolio_buying_power"
down_revision = "0013_simulation_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cash_balances",
        sa.Column("order_reserved_vnd", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.add_column(
        "cash_balances",
        sa.Column(
            "order_reserved_margin_vnd",
            sa.BigInteger(),
            server_default="0",
            nullable=False,
        ),
    )
    with op.batch_alter_table("cash_balances") as batch:
        batch.create_check_constraint(
            "ck_cash_balance_nonnegative_and_reserved",
            "balance_vnd >= 0 AND reserved_vnd >= 0 AND order_reserved_vnd >= 0 "
            "AND reserved_vnd + order_reserved_vnd <= balance_vnd "
            "AND margin_debt_vnd >= 0 AND reserved_margin_vnd >= 0 "
            "AND order_reserved_margin_vnd >= 0",
        )

    op.add_column(
        "portfolio_positions",
        sa.Column("reserved_quantity", sa.BigInteger(), server_default="0", nullable=False),
    )
    with op.batch_alter_table("portfolio_positions") as batch:
        batch.create_check_constraint(
            "ck_portfolio_position_quantities",
            "quantity >= 0 AND pending_quantity >= 0 AND reserved_quantity >= 0 "
            "AND reserved_quantity <= quantity + pending_quantity",
        )

    op.create_table(
        "order_reservations",
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("reserve_price_vnd", sa.BigInteger(), nullable=True),
        sa.Column("remaining_quantity", sa.BigInteger(), nullable=False),
        sa.Column("reserved_cash_vnd", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "reserved_margin_vnd", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column(
            "reserved_securities_quantity",
            sa.BigInteger(),
            server_default="0",
            nullable=False,
        ),
        sa.Column("fee_reserved_vnd", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("fee_incurred_vnd", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "remaining_quantity >= 0 AND reserved_cash_vnd >= 0 "
            "AND reserved_margin_vnd >= 0 AND reserved_securities_quantity >= 0 "
            "AND fee_reserved_vnd >= 0 AND fee_incurred_vnd >= 0",
            name="ck_order_reservation_nonnegative",
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.ForeignKeyConstraint(["order_id"], ["orders.order_id"]),
        sa.PrimaryKeyConstraint("order_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_order_reservation_idempotency"),
    )
    op.create_index("ix_order_reservations_account_id", "order_reservations", ["account_id"])
    op.create_index(
        "ix_order_reservations_account_status",
        "order_reservations",
        ["account_id", "status"],
    )

    op.create_table(
        "portfolio_snapshots",
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("cash_vnd", sa.BigInteger(), nullable=False),
        sa.Column("securities_vnd", sa.BigInteger(), nullable=False),
        sa.Column("receivables_vnd", sa.BigInteger(), nullable=False),
        sa.Column("payables_vnd", sa.BigInteger(), nullable=False),
        sa.Column("margin_debt_vnd", sa.BigInteger(), nullable=False),
        sa.Column("cash_advance_liability_vnd", sa.BigInteger(), nullable=False),
        sa.Column("total_assets_vnd", sa.BigInteger(), nullable=False),
        sa.Column("total_liabilities_vnd", sa.BigInteger(), nullable=False),
        sa.Column("nav_vnd", sa.BigInteger(), nullable=False),
        sa.Column("positions", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.UniqueConstraint(
            "account_id", "idempotency_key", name="uq_portfolio_snapshot_idempotency"
        ),
    )
    op.create_index("ix_portfolio_snapshots_account_id", "portfolio_snapshots", ["account_id"])
    op.create_index(
        "ix_portfolio_snapshots_account_time",
        "portfolio_snapshots",
        ["account_id", "snapshot_at"],
    )


def downgrade() -> None:
    raise RuntimeError(
        "Portfolio snapshots and order reservations are retained; downgrade would discard state."
    )
