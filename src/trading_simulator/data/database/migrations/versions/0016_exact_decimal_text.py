"""Store Decimal values as exact text in SQLite."""

import sqlalchemy as sa
from alembic import op

revision = "0016_exact_decimal_text"
down_revision = "0015_portfolio_snapshot_nav"
branch_labels = None
depends_on = None

_DECIMAL_COLUMNS = (
    ("market_quotes", "change_percent", sa.Numeric(12, 6), True),
    ("market_index_snapshots", "value", sa.Numeric(20, 6), False),
    ("market_index_snapshots", "change_points", sa.Numeric(20, 6), True),
    ("market_index_snapshots", "change_percent", sa.Numeric(12, 6), True),
    ("portfolio_positions", "average_cost", sa.Numeric(20, 6), False),
    ("risk_assessments", "margin_ratio", sa.Numeric(18, 8), False),
)


def upgrade() -> None:
    for table_name, column_name, previous_type, nullable in _DECIMAL_COLUMNS:
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.alter_column(
                column_name,
                existing_type=previous_type,
                type_=sa.Text(),
                existing_nullable=nullable,
            )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading exact Decimal text to SQLite NUMERIC may lose precision; "
        "restore a verified database backup instead."
    )
