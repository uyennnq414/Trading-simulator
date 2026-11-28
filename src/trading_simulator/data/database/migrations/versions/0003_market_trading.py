"""Add market index, snapshot identity, and order-book priority indexes.

Revision ID: 0003_market_trading
Revises: 0002_ssi_credentials
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_market_trading"
down_revision = "0002_ssi_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("market_liquidity_pools") as batch_op:
        batch_op.add_column(sa.Column("source_event_id", sa.String(length=128), nullable=True))
        batch_op.create_unique_constraint(
            "uq_liquidity_snapshot_level", ["symbol", "side", "price", "source_event_id"]
        )
    op.create_index(
        "ix_orders_book_priority",
        "orders",
        ["symbol", "side", "status", "limit_price", "priority_timestamp", "sequence_number"],
        unique=False,
    )
    op.create_table(
        "market_index_snapshots",
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("index_code", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("value", sa.Numeric(precision=20, scale=6), nullable=False),
        sa.Column("change_points", sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column("change_percent", sa.Numeric(precision=12, scale=6), nullable=True),
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.UniqueConstraint(
            "index_code", "source", "observed_at", name="uq_market_index_source_time"
        ),
    )
    op.create_index(
        "ix_market_index_code_time",
        "market_index_snapshots",
        ["index_code", "observed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_market_index_code_time", table_name="market_index_snapshots")
    op.drop_table("market_index_snapshots")
    op.drop_index("ix_orders_book_priority", table_name="orders")
    with op.batch_alter_table("market_liquidity_pools") as batch_op:
        batch_op.drop_constraint("uq_liquidity_snapshot_level", type_="unique")
        batch_op.drop_column("source_event_id")
