"""Persist execution accounting and position episodes for new executions."""

import sqlalchemy as sa
from alembic import op


revision = "0025_execution_accounting_position_episodes"
down_revision = "0024_execution_time_cost_basis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "position_episodes",
        sa.Column("episode_id", sa.Uuid(), primary_key=True),
        sa.Column("simulation_session_id", sa.Uuid(), sa.ForeignKey("simulation_sessions.simulation_session_id"), nullable=False),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("simulation_accounts.account_id"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("symbol", sa.String(16), sa.ForeignKey("securities.symbol"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(16)),
        sa.Column("history_complete", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("opening_execution_id", sa.Uuid(), sa.ForeignKey("executions.execution_id"), nullable=False),
        sa.Column("closing_execution_id", sa.Uuid(), sa.ForeignKey("executions.execution_id")),
        sa.Column("economic_quantity", sa.BigInteger(), nullable=False),
        sa.Column("realized_pnl_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("reversal_reference", sa.Uuid(), sa.ForeignKey("ledger_journals.journal_id")),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED', 'VOIDED')", name="ck_position_episode_status"),
        sa.CheckConstraint("outcome IS NULL OR outcome IN ('WIN', 'LOSS', 'BREAKEVEN')", name="ck_position_episode_outcome"),
    )
    op.create_index(
        "uq_position_episode_open_scope", "position_episodes",
        ["simulation_session_id", "account_id", "source", "symbol"], unique=True,
        sqlite_where=sa.text("status = 'OPEN'"),
    )
    op.create_index(
        "ix_position_episode_scope_closed", "position_episodes",
        ["account_id", "source", "closed_at"],
    )
    op.create_table(
        "execution_episode_links",
        sa.Column("execution_id", sa.Uuid(), sa.ForeignKey("executions.execution_id"), primary_key=True),
        sa.Column("episode_id", sa.Uuid(), sa.ForeignKey("position_episodes.episode_id"), nullable=False),
        sa.Column("reversed_by_journal_id", sa.Uuid(), sa.ForeignKey("ledger_journals.journal_id")),
    )
    op.create_index("ix_execution_episode_links_episode_id", "execution_episode_links", ["episode_id"])
    op.create_table(
        "execution_accounting",
        sa.Column("execution_id", sa.Uuid(), sa.ForeignKey("executions.execution_id"), primary_key=True),
        sa.Column("simulation_session_id", sa.Uuid(), sa.ForeignKey("simulation_sessions.simulation_session_id"), nullable=False),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("simulation_accounts.account_id"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("symbol", sa.String(16), sa.ForeignKey("securities.symbol"), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("gross_value_vnd", sa.BigInteger(), nullable=False),
        sa.Column("buy_fee_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("sell_fee_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("sell_tax_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cogs_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("realized_pnl_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("remaining_cost_vnd", sa.BigInteger(), nullable=False),
        sa.Column("economic_quantity_after", sa.BigInteger(), nullable=False),
        sa.Column("journal_id", sa.Uuid(), sa.ForeignKey("ledger_journals.journal_id"), nullable=False),
        sa.Column("reversed_by_journal_id", sa.Uuid(), sa.ForeignKey("ledger_journals.journal_id")),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_execution_accounting_quantity"),
    )
    op.create_index("ix_execution_accounting_session_time", "execution_accounting", ["simulation_session_id", "executed_at"])
    op.create_index("ix_execution_accounting_scope_symbol", "execution_accounting", ["account_id", "source", "symbol", "executed_at"])


def downgrade() -> None:
    op.drop_index("ix_execution_accounting_scope_symbol", table_name="execution_accounting")
    op.drop_index("ix_execution_accounting_session_time", table_name="execution_accounting")
    op.drop_table("execution_accounting")
    op.drop_index("ix_execution_episode_links_episode_id", table_name="execution_episode_links")
    op.drop_table("execution_episode_links")
    op.drop_index("ix_position_episode_scope_closed", table_name="position_episodes")
    op.drop_index("uq_position_episode_open_scope", table_name="position_episodes")
    op.drop_table("position_episodes")
