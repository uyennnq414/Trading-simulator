"""Persist raw snapshot reconciliation outcomes and per-symbol watermarks."""

import sqlalchemy as sa
from alembic import op

revision = "0009_snapshot_reconciliation"
down_revision = "0008_liquidity_reservations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_snapshot_audit",
        sa.Column("audit_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source_event_id", sa.String(length=128), nullable=True),
        sa.Column("symbol", sa.String(length=16), nullable=True),
        sa.Column("sequence", sa.BigInteger(), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("raw_payload", sa.JSON(), nullable=False),
        sa.Column("normalized_payload", sa.JSON(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("audit_id"),
    )
    op.create_index(
        "ix_market_snapshot_audit_source_fingerprint",
        "market_snapshot_audit",
        ["source", "fingerprint"],
    )
    op.create_index(
        "ix_market_snapshot_audit_symbol_created",
        "market_snapshot_audit",
        ["symbol", "created_at"],
    )
    op.create_index(
        "ix_market_snapshot_audit_status_created",
        "market_snapshot_audit",
        ["status", "created_at"],
    )
    op.create_table(
        "market_snapshot_states",
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.Column("last_fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("source", "symbol"),
    )
    op.create_index(
        "ix_market_snapshot_state_symbol",
        "market_snapshot_states",
        ["symbol"],
    )


def downgrade() -> None:
    op.drop_index("ix_market_snapshot_state_symbol", table_name="market_snapshot_states")
    op.drop_table("market_snapshot_states")
    op.drop_index("ix_market_snapshot_audit_status_created", table_name="market_snapshot_audit")
    op.drop_index("ix_market_snapshot_audit_symbol_created", table_name="market_snapshot_audit")
    op.drop_index(
        "ix_market_snapshot_audit_source_fingerprint",
        table_name="market_snapshot_audit",
    )
    op.drop_table("market_snapshot_audit")
