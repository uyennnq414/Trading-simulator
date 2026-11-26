"""Track executed sales pending securities delivery without valuing them as holdings."""

import sqlalchemy as sa
from alembic import op

revision = "0018_pending_delivery_quantity"
down_revision = "0017_ledger_reversal_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_positions") as batch_op:
        batch_op.drop_constraint("ck_portfolio_position_quantities", type_="check")
        batch_op.add_column(
            sa.Column(
                "pending_delivery_quantity",
                sa.BigInteger(),
                nullable=False,
                server_default="0",
            )
        )
        batch_op.create_check_constraint(
            "ck_portfolio_position_quantities",
            "quantity >= 0 AND pending_quantity >= 0 AND reserved_quantity >= 0 "
            "AND pending_delivery_quantity >= 0 "
            "AND reserved_quantity <= quantity + pending_quantity",
        )
    op.execute(
        sa.text(
            "UPDATE portfolio_positions "
            "SET pending_delivery_quantity = COALESCE(("
            "SELECT SUM(obligation.quantity) "
            "FROM settlement_obligations AS obligation "
            "WHERE obligation.account_id = portfolio_positions.account_id "
            "AND obligation.symbol = portfolio_positions.symbol "
            "AND obligation.side = 'SELL' "
            "AND obligation.status IN ('PENDING', 'NEEDS_CALENDAR')"
            "), 0)"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("portfolio_positions") as batch_op:
        batch_op.drop_constraint("ck_portfolio_position_quantities", type_="check")
        batch_op.drop_column("pending_delivery_quantity")
        batch_op.create_check_constraint(
            "ck_portfolio_position_quantities",
            "quantity >= 0 AND pending_quantity >= 0 AND reserved_quantity >= 0 "
            "AND reserved_quantity <= quantity + pending_quantity",
        )
