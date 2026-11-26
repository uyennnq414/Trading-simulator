"""Persistent SSI display cache, independent of execution and accounting."""

from alembic import op
import sqlalchemy as sa

revision = "0028_market_display_cache"
down_revision = "0027_market_event_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_display_cache",
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("data_kind", sa.String(24), nullable=False),
        sa.Column("entity", sa.String(128), nullable=False),
        sa.Column("timeframe", sa.String(16), nullable=False),
        sa.Column("timestamp_raw", sa.String(64), nullable=False),
        sa.Column("trading_date", sa.Date(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data_status", sa.String(32), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("source", "data_kind", "entity", "timeframe", "timestamp_raw"),
        sa.CheckConstraint("source = 'SSI'", name="ck_market_display_source"),
    )
    op.create_index("ix_market_display_lookup", "market_display_cache", ["source", "data_kind", "entity", "timeframe", "trading_date", "timestamp_raw"])
    op.create_index("ix_market_display_refresh", "market_display_cache", ["source", "data_kind", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_market_display_refresh", table_name="market_display_cache")
    op.drop_index("ix_market_display_lookup", table_name="market_display_cache")
    op.drop_table("market_display_cache")
