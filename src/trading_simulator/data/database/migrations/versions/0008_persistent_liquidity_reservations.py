"""Persist liquidity reservations and reconciliation state."""

import sqlalchemy as sa
from alembic import op

revision = "0008_liquidity_reservations"
down_revision = "0007_ledger_immutability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "market_liquidity_pools",
        sa.Column(
            "needs_reconciliation",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_table(
        "liquidity_reservations",
        sa.Column("reservation_id", sa.Uuid(), nullable=False),
        sa.Column("pool_id", sa.Uuid(), nullable=False),
        sa.Column("original_quantity", sa.BigInteger(), nullable=False),
        sa.Column("remaining_quantity", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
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
        sa.CheckConstraint(
            "original_quantity > 0 AND remaining_quantity >= 0 "
            "AND remaining_quantity <= original_quantity",
            name="ck_liquidity_reservation_quantities",
        ),
        sa.ForeignKeyConstraint(["pool_id"], ["market_liquidity_pools.pool_id"]),
        sa.PrimaryKeyConstraint("reservation_id"),
    )
    op.create_index(
        "ix_liquidity_reservations_pool_id",
        "liquidity_reservations",
        ["pool_id"],
    )
    op.create_index(
        "ix_liquidity_reservations_pool_status",
        "liquidity_reservations",
        ["pool_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_liquidity_reservations_pool_status", table_name="liquidity_reservations")
    op.drop_index("ix_liquidity_reservations_pool_id", table_name="liquidity_reservations")
    op.drop_table("liquidity_reservations")
    op.drop_column("market_liquidity_pools", "needs_reconciliation")
