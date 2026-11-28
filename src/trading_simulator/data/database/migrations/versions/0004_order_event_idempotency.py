"""Persist order-event idempotency keys.

Revision ID: 0004_order_event_idempotency
Revises: 0003_market_trading
"""
import sqlalchemy as sa
from alembic import op

revision = "0004_order_event_idempotency"
down_revision = "0003_market_trading"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "order_events",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_order_events_idempotency_key",
        "order_events",
        ["idempotency_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_order_events_idempotency_key", table_name="order_events")
    op.drop_column("order_events", "idempotency_key")
