"""Enforce NAV composition on persisted portfolio snapshots."""

from alembic import op

revision = "0015_portfolio_snapshot_nav"
down_revision = "0014_portfolio_buying_power"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portfolio_snapshots") as batch_op:
        batch_op.create_check_constraint(
            "ck_portfolio_snapshot_nav",
            "nav_vnd = total_assets_vnd - total_liabilities_vnd",
        )


def downgrade() -> None:
    with op.batch_alter_table("portfolio_snapshots") as batch_op:
        batch_op.drop_constraint("ck_portfolio_snapshot_nav", type_="check")
