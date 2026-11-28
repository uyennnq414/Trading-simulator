"""Add immutable reversal references to securities ledger.

Revision ID: 0005_securities_ledger_reversals
Revises: 0004_order_event_idempotency
"""
import sqlalchemy as sa
from alembic import op

revision = "0005_securities_ledger_reversals"
down_revision = "0004_order_event_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("securities_ledger_entries") as batch_op:
        batch_op.add_column(sa.Column("reversal_of", sa.Uuid(), nullable=True))
        batch_op.create_foreign_key(
            "fk_securities_ledger_entries_reversal_of",
            "securities_ledger_entries",
            ["reversal_of"],
            ["entry_id"],
        )
        batch_op.create_unique_constraint(
            "uq_securities_ledger_reversal", ["reversal_of"]
        )
    with op.batch_alter_table("cash_ledger_entries") as batch_op:
        batch_op.create_unique_constraint("uq_cash_ledger_reversal", ["reversal_of"])


def downgrade() -> None:
    with op.batch_alter_table("cash_ledger_entries") as batch_op:
        batch_op.drop_constraint("uq_cash_ledger_reversal", type_="unique")
    with op.batch_alter_table("securities_ledger_entries") as batch_op:
        batch_op.drop_constraint("uq_securities_ledger_reversal", type_="unique")
        batch_op.drop_constraint(
            "fk_securities_ledger_entries_reversal_of", type_="foreignkey"
        )
        batch_op.drop_column("reversal_of")
