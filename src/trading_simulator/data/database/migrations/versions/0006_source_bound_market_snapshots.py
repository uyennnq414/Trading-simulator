"""Record source-bound snapshot fingerprints for reconciliation.

Revision ID: 0006_source_snapshots
Revises: 0005_securities_ledger_reversals
"""
import sqlalchemy as sa
from alembic import op

revision = "0006_source_snapshots"
down_revision = "0005_securities_ledger_reversals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("market_liquidity_pools") as batch_op:
        batch_op.drop_constraint("uq_liquidity_snapshot_level", type_="unique")
        batch_op.add_column(sa.Column("source", sa.String(length=16), nullable=True))
    op.execute("UPDATE market_liquidity_pools SET source = 'FAKE' WHERE source IS NULL")
    with op.batch_alter_table("market_liquidity_pools") as batch_op:
        batch_op.alter_column(
            "source",
            existing_type=sa.String(length=16),
            nullable=False,
        )
        batch_op.create_unique_constraint(
            "uq_liquidity_snapshot_level",
            ["source", "symbol", "side", "price", "source_event_id"],
        )
    op.create_table(
        "market_snapshot_receipts",
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source_event_id", sa.String(length=128), nullable=True),
        sa.Column("sequence", sa.BigInteger(), nullable=True),
        sa.Column("semantics", sa.String(length=16), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["symbol"], ["securities.symbol"]),
        sa.PrimaryKeyConstraint("receipt_id"),
        sa.UniqueConstraint(
            "source", "symbol", "fingerprint", name="uq_market_snapshot_fingerprint"
        ),
    )
    op.create_index(
        "ix_market_snapshot_source_symbol_time",
        "market_snapshot_receipts",
        ["source", "symbol", "observed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_market_snapshot_source_symbol_time", table_name="market_snapshot_receipts"
    )
    op.drop_table("market_snapshot_receipts")
    with op.batch_alter_table("market_liquidity_pools") as batch_op:
        batch_op.drop_constraint("uq_liquidity_snapshot_level", type_="unique")
        batch_op.drop_column("source")
        batch_op.create_unique_constraint(
            "uq_liquidity_snapshot_level",
            ["symbol", "side", "price", "source_event_id"],
        )
