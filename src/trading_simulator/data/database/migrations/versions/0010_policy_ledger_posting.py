"""Add simulation profile links, balanced journals, and settlement obligations."""

import sqlalchemy as sa
from alembic import op

revision = "0010_policy_ledger"
down_revision = "0009_snapshot_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "simulation_accounts",
        sa.Column("account_type", sa.String(length=8), nullable=False, server_default="CASH"),
    )
    op.add_column(
        "executions", sa.Column("profile_id", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "executions", sa.Column("policy_version", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "portfolio_positions",
        sa.Column("pending_quantity", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "cash_balances",
        sa.Column("margin_debt_vnd", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "cash_balances",
        sa.Column("reserved_margin_vnd", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.create_table(
        "ledger_journals",
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("reference_type", sa.String(length=32), nullable=False),
        sa.Column("reference_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column("reversal_of", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.ForeignKeyConstraint(["reversal_of"], ["ledger_journals.journal_id"]),
        sa.PrimaryKeyConstraint("journal_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_ledger_journals_idempotency"),
        sa.UniqueConstraint("reversal_of", name="uq_ledger_journal_reversal"),
    )
    op.create_index("ix_ledger_journals_account_id", "ledger_journals", ["account_id"])
    op.create_index(
        "ix_ledger_journals_account_created", "ledger_journals", ["account_id", "created_at"]
    )
    op.create_index(
        "ix_ledger_journals_reference",
        "ledger_journals",
        ["reference_type", "reference_id"],
    )
    op.create_table(
        "ledger_postings",
        sa.Column("posting_id", sa.Uuid(), nullable=False),
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("account_code", sa.String(length=64), nullable=False),
        sa.Column("debit_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("credit_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "debit_vnd >= 0 AND credit_vnd >= 0 "
            "AND ((debit_vnd = 0 AND credit_vnd > 0) "
            "OR (credit_vnd = 0 AND debit_vnd > 0))",
            name="ck_ledger_posting_single_positive_side",
        ),
        sa.ForeignKeyConstraint(["journal_id"], ["ledger_journals.journal_id"]),
        sa.PrimaryKeyConstraint("posting_id"),
    )
    op.create_index("ix_ledger_postings_journal", "ledger_postings", ["journal_id"])
    op.create_table(
        "settlement_obligations",
        sa.Column("settlement_id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=16), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("gross_value_vnd", sa.BigInteger(), nullable=False),
        sa.Column("fee_vnd", sa.BigInteger(), nullable=False),
        sa.Column("tax_vnd", sa.BigInteger(), nullable=False),
        sa.Column("net_value_vnd", sa.BigInteger(), nullable=False),
        sa.Column("realized_pnl_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cash_funded_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("margin_funded_vnd", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "quantity > 0 AND gross_value_vnd >= 0 AND fee_vnd >= 0 AND tax_vnd >= 0 "
            "AND net_value_vnd >= 0 AND cash_funded_vnd >= 0 AND margin_funded_vnd >= 0",
            name="ck_settlement_obligation_amounts",
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.ForeignKeyConstraint(["execution_id"], ["executions.execution_id"]),
        sa.ForeignKeyConstraint(["symbol"], ["securities.symbol"]),
        sa.PrimaryKeyConstraint("settlement_id"),
        sa.UniqueConstraint("execution_id", name="uq_settlement_execution"),
        sa.UniqueConstraint("idempotency_key", name="uq_settlement_obligation_idempotency"),
    )
    op.create_index("ix_settlement_obligations_account_id", "settlement_obligations", ["account_id"])
    op.create_index("ix_settlement_obligations_symbol", "settlement_obligations", ["symbol"])
    op.create_index(
        "ix_settlement_due_status", "settlement_obligations", ["due_date", "status"]
    )

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        for table in ("ledger_journals", "ledger_postings"):
            op.execute(
                f"""
                CREATE TRIGGER {table}_append_only
                BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION reject_ledger_mutation()
                """
            )
    elif dialect == "sqlite":
        for table in ("ledger_journals", "ledger_postings"):
            op.execute(
                f"""
                CREATE TRIGGER {table}_reject_update
                BEFORE UPDATE ON {table}
                BEGIN
                    SELECT RAISE(ABORT, 'ledger rows are append-only; insert a reversal instead');
                END
                """
            )
            op.execute(
                f"""
                CREATE TRIGGER {table}_reject_delete
                BEFORE DELETE ON {table}
                BEGIN
                    SELECT RAISE(ABORT, 'ledger rows are append-only; insert a reversal instead');
                END
                """
            )
    else:
        raise RuntimeError(f"Ledger immutability is unsupported for database dialect {dialect!r}.")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        for table in ("ledger_journals", "ledger_postings"):
            op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
    elif dialect == "sqlite":
        for table in ("ledger_journals", "ledger_postings"):
            op.execute(f"DROP TRIGGER {table}_reject_delete")
            op.execute(f"DROP TRIGGER {table}_reject_update")
    else:
        raise RuntimeError(f"Ledger immutability is unsupported for database dialect {dialect!r}.")

    op.drop_index("ix_settlement_due_status", table_name="settlement_obligations")
    op.drop_index("ix_settlement_obligations_symbol", table_name="settlement_obligations")
    op.drop_index("ix_settlement_obligations_account_id", table_name="settlement_obligations")
    op.drop_table("settlement_obligations")
    op.drop_index("ix_ledger_postings_journal", table_name="ledger_postings")
    op.drop_table("ledger_postings")
    op.drop_index("ix_ledger_journals_reference", table_name="ledger_journals")
    op.drop_index("ix_ledger_journals_account_created", table_name="ledger_journals")
    op.drop_index("ix_ledger_journals_account_id", table_name="ledger_journals")
    op.drop_table("ledger_journals")
    op.drop_column("cash_balances", "reserved_margin_vnd")
    op.drop_column("cash_balances", "margin_debt_vnd")
    op.drop_column("portfolio_positions", "pending_quantity")
    op.drop_column("executions", "policy_version")
    op.drop_column("executions", "profile_id")
    op.drop_column("simulation_accounts", "account_type")
