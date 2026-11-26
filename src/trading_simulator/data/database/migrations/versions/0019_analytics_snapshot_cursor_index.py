"""Support deterministic cursor ordering for snapshot analytics."""

from alembic import op

revision = "0019_analytics_snapshot_cursor_index"
down_revision = "0018_pending_delivery_quantity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index(
        "ix_portfolio_snapshots_account_time",
        table_name="portfolio_snapshots",
    )
    op.create_index(
        "ix_portfolio_snapshots_account_time_id",
        "portfolio_snapshots",
        ["account_id", "snapshot_at", "snapshot_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_portfolio_snapshots_account_time_id",
        table_name="portfolio_snapshots",
    )
    op.create_index(
        "ix_portfolio_snapshots_account_time",
        "portfolio_snapshots",
        ["account_id", "snapshot_at"],
    )
