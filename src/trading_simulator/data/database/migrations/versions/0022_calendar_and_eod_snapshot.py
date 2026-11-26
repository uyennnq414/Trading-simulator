"""Persist versioned market close inputs and idempotent EOD snapshot state."""

import sqlalchemy as sa
from alembic import op

revision = "0022_calendar_and_eod_snapshot"
down_revision = "0021_conditional_order_expiry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "portfolio_snapshots",
        sa.Column("snapshot_type", sa.String(16), nullable=False, server_default="UNKNOWN"),
    )
    op.add_column("portfolio_snapshots", sa.Column("trading_date", sa.Date(), nullable=True))
    op.add_column(
        "portfolio_snapshots",
        sa.Column("quality_status", sa.String(16), nullable=False, server_default="UNKNOWN"),
    )
    with op.batch_alter_table("portfolio_snapshots") as batch:
        batch.create_check_constraint(
            "ck_portfolio_snapshot_type", "snapshot_type IN ('UNKNOWN', 'INTRADAY', 'EOD')"
        )
        batch.create_check_constraint(
            "ck_portfolio_snapshot_quality", "quality_status IN ('VALID', 'INVALID', 'UNKNOWN')"
        )
        batch.create_check_constraint(
            "ck_portfolio_snapshot_eod_date",
            "snapshot_type != 'EOD' OR trading_date IS NOT NULL",
        )
        batch.create_index(
            "uq_portfolio_snapshot_eod_day",
            ["account_id", "source", "trading_date"],
            unique=True,
            sqlite_where=sa.text("snapshot_type = 'EOD'"),
        )
        batch.create_index(
            "ix_portfolio_snapshot_eod_history",
            ["account_id", "trading_date", "snapshot_type", "quality_status"],
        )

    op.create_table(
        "eod_snapshot_runs",
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("simulation_session_id", sa.Uuid(), sa.ForeignKey("simulation_sessions.simulation_session_id"), nullable=False),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("simulation_accounts.account_id"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("trading_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="EOD_PENDING"),
        sa.Column("reason", sa.Text()),
        sa.Column("snapshot_id", sa.Uuid(), sa.ForeignKey("portfolio_snapshots.snapshot_id")),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("simulation_session_id", "account_id", "source", "trading_date", name="uq_eod_snapshot_run_scope_day"),
        sa.CheckConstraint("status IN ('EOD_PENDING', 'COMPLETE', 'UNAVAILABLE', 'NOT_APPLICABLE')", name="ck_eod_snapshot_run_status"),
    )
    op.create_index("ix_eod_snapshot_runs_pending", "eod_snapshot_runs", ["status", "last_attempt_at", "trading_date", "run_id"])

    op.create_table(
        "market_close_prices",
        sa.Column("close_price_id", sa.Uuid(), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("symbol", sa.String(16), sa.ForeignKey("securities.symbol"), nullable=False),
        sa.Column("trading_date", sa.Date(), nullable=False),
        sa.Column("close_price_vnd", sa.BigInteger(), nullable=False),
        sa.Column("price_basis", sa.String(24), nullable=False),
        sa.Column("policy_version", sa.String(32)),
        sa.Column("source_reference", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_event_id", sa.String(128), nullable=False),
        sa.UniqueConstraint("source", "symbol", "trading_date", name="uq_market_close_source_symbol_day"),
        sa.CheckConstraint("close_price_vnd > 0", name="ck_market_close_price_positive"),
        sa.CheckConstraint("price_basis IN ('OFFICIAL_CLOSE', 'POLICY_VALUATION')", name="ck_market_close_price_basis"),
    )
    op.create_index("ix_market_close_source_day_symbol", "market_close_prices", ["source", "trading_date", "symbol"])

    op.create_table(
        "market_session_status_observations",
        sa.Column("observation_id", sa.Uuid(), primary_key=True),
        sa.Column("exchange", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("trading_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_event_id", sa.String(128), nullable=False),
        sa.UniqueConstraint("exchange", "source", "trading_date", "source_event_id", name="uq_market_session_status_event"),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_market_session_status"),
    )
    op.create_index("ix_market_session_status_day", "market_session_status_observations", ["exchange", "source", "trading_date", "status", "observed_at"])

    op.create_table(
        "portfolio_snapshot_quality_audits",
        sa.Column("audit_id", sa.Uuid(), primary_key=True),
        sa.Column("snapshot_id", sa.Uuid(), sa.ForeignKey("portfolio_snapshots.snapshot_id"), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_snapshot_quality_audit_idempotency"),
    )
    op.create_index("ix_snapshot_quality_audit_snapshot", "portfolio_snapshot_quality_audits", ["snapshot_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_snapshot_quality_audit_snapshot", table_name="portfolio_snapshot_quality_audits")
    op.drop_table("portfolio_snapshot_quality_audits")
    op.drop_index("ix_market_session_status_day", table_name="market_session_status_observations")
    op.drop_table("market_session_status_observations")
    op.drop_index("ix_market_close_source_day_symbol", table_name="market_close_prices")
    op.drop_table("market_close_prices")
    op.drop_index("ix_eod_snapshot_runs_pending", table_name="eod_snapshot_runs")
    op.drop_table("eod_snapshot_runs")
    with op.batch_alter_table("portfolio_snapshots") as batch:
        batch.drop_index("ix_portfolio_snapshot_eod_history")
        batch.drop_index("uq_portfolio_snapshot_eod_day")
        batch.drop_constraint("ck_portfolio_snapshot_eod_date", type_="check")
        batch.drop_constraint("ck_portfolio_snapshot_quality", type_="check")
        batch.drop_constraint("ck_portfolio_snapshot_type", type_="check")
        batch.drop_column("quality_status")
        batch.drop_column("trading_date")
        batch.drop_column("snapshot_type")
