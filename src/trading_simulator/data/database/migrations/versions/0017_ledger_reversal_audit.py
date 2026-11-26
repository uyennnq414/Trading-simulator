"""Add persisted posted state and append-only ledger reversal audit trail."""

import sqlalchemy as sa
from alembic import op

revision = "0017_ledger_reversal_audit"
down_revision = "0016_exact_decimal_text"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("ledger_journals") as batch_op:
        batch_op.add_column(
            sa.Column("reversal_reason", sa.Text(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("status", sa.String(length=16), nullable=False, server_default="POSTED")
        )

    op.create_table(
        "ledger_reversal_audits",
        sa.Column("audit_id", sa.Uuid(), nullable=False),
        sa.Column("original_journal_entry_id", sa.Uuid(), nullable=False),
        sa.Column("reversal_journal_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_reference", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["original_journal_entry_id"], ["ledger_journals.journal_id"]),
        sa.ForeignKeyConstraint(["reversal_journal_id"], ["ledger_journals.journal_id"]),
        sa.PrimaryKeyConstraint("audit_id"),
        sa.UniqueConstraint("original_journal_entry_id", name="uq_ledger_reversal_audit_original"),
        sa.UniqueConstraint("reversal_journal_id", name="uq_ledger_reversal_audit_reversal"),
        sa.UniqueConstraint("idempotency_key", name="uq_ledger_reversal_audit_idempotency"),
    )
    op.create_index(
        "ix_ledger_reversal_audits_original_journal_entry_id",
        "ledger_reversal_audits",
        ["original_journal_entry_id"],
    )
    op.create_index(
        "ix_ledger_reversal_audits_reversal_journal_id",
        "ledger_reversal_audits",
        ["reversal_journal_id"],
    )
    op.execute(
        """CREATE TRIGGER ledger_reversal_audits_reject_update
        BEFORE UPDATE ON ledger_reversal_audits
        BEGIN SELECT RAISE(ABORT, 'ledger reversal audit is append-only'); END"""
    )
    op.execute(
        """CREATE TRIGGER ledger_reversal_audits_reject_delete
        BEFORE DELETE ON ledger_reversal_audits
        BEGIN SELECT RAISE(ABORT, 'ledger reversal audit is append-only'); END"""
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER ledger_reversal_audits_reject_delete")
    op.execute("DROP TRIGGER ledger_reversal_audits_reject_update")
    op.drop_index(
        "ix_ledger_reversal_audits_reversal_journal_id", table_name="ledger_reversal_audits"
    )
    op.drop_index(
        "ix_ledger_reversal_audits_original_journal_entry_id", table_name="ledger_reversal_audits"
    )
    op.drop_table("ledger_reversal_audits")
    with op.batch_alter_table("ledger_journals") as batch_op:
        batch_op.drop_column("status")
        batch_op.drop_column("reversal_reason")
