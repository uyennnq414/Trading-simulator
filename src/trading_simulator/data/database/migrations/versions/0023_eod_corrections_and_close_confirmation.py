"""Allow audited EOD corrections and explicit official-close confirmation."""

from alembic import op
import sqlalchemy as sa

revision = "0023_eod_corrections_and_close_confirmation"
down_revision = "0022_calendar_and_eod_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Rebuild this table so SQLite can add the two foreign-key constraints while
    # preserving the existing table rows, checks, unique constraints, and indexes.
    op.drop_index("uq_portfolio_snapshot_eod_day", table_name="portfolio_snapshots")
    op.execute("PRAGMA defer_foreign_keys=ON")
    with op.batch_alter_table("portfolio_snapshots", recreate="always") as batch:
        batch.add_column(
            sa.Column(
                "supersedes_snapshot_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "portfolio_snapshots.snapshot_id",
                    name="fk_portfolio_snapshot_supersedes",
                ),
                nullable=True,
            )
        )
        batch.add_column(sa.Column("correction_reason", sa.Text(), nullable=True))
        batch.add_column(sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(
            sa.Column(
                "correction_audit_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "portfolio_snapshot_quality_audits.audit_id",
                    name="fk_portfolio_snapshot_correction_audit",
                ),
                nullable=True,
            )
        )
    op.create_index(
        "uq_portfolio_snapshot_correction_audit",
        "portfolio_snapshots",
        ["correction_audit_id"],
        unique=True,
    )
    op.create_index(
        "ix_portfolio_snapshot_supersedes",
        "portfolio_snapshots",
        ["supersedes_snapshot_id"],
    )
    op.create_index(
        "uq_portfolio_snapshot_eod_day",
        "portfolio_snapshots",
        ["account_id", "source", "trading_date"],
        unique=True,
        sqlite_where=sa.text("snapshot_type = 'EOD' AND quality_status = 'VALID'"),
    )

    op.add_column("market_quotes", sa.Column("trading_date", sa.Date(), nullable=True))
    op.add_column(
        "market_quotes",
        sa.Column("price_type", sa.String(24), nullable=False, server_default="UNKNOWN"),
    )
    op.add_column(
        "market_quotes", sa.Column("confirmation_reference", sa.String(512), nullable=True)
    )
    op.create_index(
        "ix_market_quotes_close_lookup",
        "market_quotes",
        ["symbol", "source", "trading_date", "price_type"],
    )

    op.add_column(
        "market_index_snapshots", sa.Column("trading_date", sa.Date(), nullable=True)
    )
    op.add_column(
        "market_index_snapshots",
        sa.Column("price_type", sa.String(24), nullable=False, server_default="UNKNOWN"),
    )
    op.add_column(
        "market_index_snapshots",
        sa.Column("confirmation_reference", sa.String(512), nullable=True),
    )
    op.create_index(
        "ix_market_index_close_lookup",
        "market_index_snapshots",
        ["index_code", "source", "trading_date", "price_type"],
    )

    op.add_column(
        "market_close_prices",
        sa.Column("price_type", sa.String(24), nullable=False, server_default="UNKNOWN"),
    )
    op.add_column(
        "market_close_prices",
        sa.Column("confirmation_reference", sa.String(512), nullable=True),
    )

    # SQLite CHECK constraints cannot be added in-place; triggers enforce the same rules.
    for table, trigger_prefix in (
        ("market_quotes", "market_quote"),
        ("market_index_snapshots", "market_index"),
        ("market_close_prices", "market_close"),
    ):
        for operation in ("INSERT", "UPDATE"):
            trigger = f"trg_{trigger_prefix}_price_confirmation_{operation.lower()}"
            op.execute(
                f"""CREATE TRIGGER {trigger} BEFORE {operation} ON {table}
                WHEN NEW.price_type NOT IN ('UNKNOWN', 'REALTIME', 'OFFICIAL_CLOSE', 'POLICY_VALUATION')
                  OR (NEW.price_type = 'OFFICIAL_CLOSE' AND (
                      {"NEW.trading_date IS NULL OR" if table != "market_close_prices" else ""}
                      NEW.confirmation_reference IS NULL OR length(trim(NEW.confirmation_reference)) = 0
                  ))
                BEGIN SELECT RAISE(ABORT, 'invalid price confirmation metadata'); END"""
            )

    op.execute(
        """CREATE TRIGGER trg_portfolio_snapshot_correction_metadata_insert
        BEFORE INSERT ON portfolio_snapshots
        WHEN (NEW.supersedes_snapshot_id IS NOT NULL AND NEW.snapshot_type != 'EOD')
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.correction_reason IS NULL))
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.corrected_at IS NULL))
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.correction_audit_id IS NULL))
        BEGIN SELECT RAISE(ABORT, 'invalid EOD correction metadata'); END"""
    )
    op.execute(
        """CREATE TRIGGER trg_portfolio_snapshot_correction_metadata_update
        BEFORE UPDATE OF supersedes_snapshot_id, correction_reason, corrected_at, correction_audit_id, snapshot_type
        ON portfolio_snapshots
        WHEN (NEW.supersedes_snapshot_id IS NOT NULL AND NEW.snapshot_type != 'EOD')
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.correction_reason IS NULL))
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.corrected_at IS NULL))
          OR ((NEW.supersedes_snapshot_id IS NULL) != (NEW.correction_audit_id IS NULL))
        BEGIN SELECT RAISE(ABORT, 'invalid EOD correction metadata'); END"""
    )


def downgrade() -> None:
    duplicates = op.get_bind().execute(
        sa.text(
            "SELECT account_id, source, trading_date FROM portfolio_snapshots "
            "WHERE snapshot_type = 'EOD' GROUP BY account_id, source, trading_date "
            "HAVING count(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicates is not None:
        raise RuntimeError(
            "Cannot downgrade EOD correction schema while multiple EOD versions are retained."
        )
    op.execute("PRAGMA defer_foreign_keys=ON")
    for trigger in (
        "trg_portfolio_snapshot_correction_metadata_update",
        "trg_portfolio_snapshot_correction_metadata_insert",
        "trg_market_close_price_confirmation_update",
        "trg_market_close_price_confirmation_insert",
        "trg_market_index_price_confirmation_update",
        "trg_market_index_price_confirmation_insert",
        "trg_market_quote_price_confirmation_update",
        "trg_market_quote_price_confirmation_insert",
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger}")

    op.drop_index("ix_market_index_close_lookup", table_name="market_index_snapshots")
    op.drop_index("ix_market_quotes_close_lookup", table_name="market_quotes")
    op.drop_index("uq_portfolio_snapshot_eod_day", table_name="portfolio_snapshots")
    op.drop_index("ix_portfolio_snapshot_supersedes", table_name="portfolio_snapshots")
    op.drop_index("uq_portfolio_snapshot_correction_audit", table_name="portfolio_snapshots")
    with op.batch_alter_table("market_close_prices", recreate="always") as batch:
        batch.drop_column("confirmation_reference")
        batch.drop_column("price_type")
    with op.batch_alter_table("market_index_snapshots", recreate="always") as batch:
        batch.drop_column("confirmation_reference")
        batch.drop_column("price_type")
        batch.drop_column("trading_date")
    with op.batch_alter_table("market_quotes", recreate="always") as batch:
        batch.drop_column("confirmation_reference")
        batch.drop_column("price_type")
        batch.drop_column("trading_date")
    with op.batch_alter_table("portfolio_snapshots", recreate="always") as batch:
        batch.drop_column("correction_audit_id")
        batch.drop_column("corrected_at")
        batch.drop_column("correction_reason")
        batch.drop_column("supersedes_snapshot_id")
    op.create_index(
        "uq_portfolio_snapshot_eod_day",
        "portfolio_snapshots",
        ["account_id", "source", "trading_date"],
        unique=True,
        sqlite_where=sa.text("snapshot_type = 'EOD'"),
    )
