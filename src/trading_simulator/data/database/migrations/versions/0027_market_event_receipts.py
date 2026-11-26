"""Persist market-event identity and pending trade dispatch state."""

import sqlalchemy as sa
from alembic import op

revision = "0027_market_event_receipts"
down_revision = "0026_security_sector"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_event_receipts",
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("scope_key", sa.String(length=64), nullable=False),
        sa.Column("source_event_id", sa.String(length=128), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSED', 'QUARANTINED')",
            name="ck_market_event_receipt_status",
        ),
        sa.PrimaryKeyConstraint("receipt_id"),
        sa.UniqueConstraint(
            "source",
            "event_type",
            "scope_key",
            "source_event_id",
            name="uq_market_event_receipt_identity",
        ),
    )
    op.create_index(
        "ix_market_event_receipt_scope_time",
        "market_event_receipts",
        ["source", "event_type", "scope_key", "observed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_market_event_receipt_scope_time",
        table_name="market_event_receipts",
    )
    op.drop_table("market_event_receipts")
