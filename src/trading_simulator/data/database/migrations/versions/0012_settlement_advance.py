"""Add settlement audit, attempts, and cash advances."""

import sqlalchemy as sa
from alembic import op

revision = "0012_settlement_advance"
down_revision = "0011_risk_assessments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "settlement_obligations",
        sa.Column("calendar_version", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "settlement_obligations",
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_table(
        "settlement_audits",
        sa.Column("audit_id", sa.Uuid(), nullable=False),
        sa.Column("settlement_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("calendar_version", sa.String(length=32), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"], ["settlement_obligations.settlement_id"]
        ),
        sa.PrimaryKeyConstraint("audit_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_settlement_audit_idempotency"),
    )
    op.create_index(
        "ix_settlement_audits_settlement_time",
        "settlement_audits",
        ["settlement_id", "occurred_at"],
    )
    op.create_table(
        "cash_advances",
        sa.Column("advance_id", sa.Uuid(), nullable=False),
        sa.Column("settlement_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("amount_vnd", sa.BigInteger(), nullable=False),
        sa.Column("fee_vnd", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("days_used", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("credited_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount_vnd > 0", name="ck_cash_advance_positive_amount"),
        sa.ForeignKeyConstraint(
            ["settlement_id"], ["settlement_obligations.settlement_id"]
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.PrimaryKeyConstraint("advance_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_cash_advance_idempotency"),
    )
    op.create_index(
        "ix_cash_advances_settlement_status",
        "cash_advances",
        ["settlement_id", "status"],
    )
    op.create_index("ix_cash_advances_account_id", "cash_advances", ["account_id"])
    op.create_table(
        "cash_advance_audits",
        sa.Column("audit_id", sa.Uuid(), nullable=False),
        sa.Column("advance_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["advance_id"], ["cash_advances.advance_id"]),
        sa.PrimaryKeyConstraint("audit_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_cash_advance_audit_key"),
    )
    op.create_index(
        "ix_cash_advance_audits_advance_id",
        "cash_advance_audits",
        ["advance_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_cash_advance_audits_advance_id", table_name="cash_advance_audits")
    op.drop_table("cash_advance_audits")
    op.drop_index("ix_cash_advances_account_id", table_name="cash_advances")
    op.drop_index("ix_cash_advances_settlement_status", table_name="cash_advances")
    op.drop_table("cash_advances")
    op.drop_index("ix_settlement_audits_settlement_time", table_name="settlement_audits")
    op.drop_table("settlement_audits")
    op.drop_column("settlement_obligations", "attempt_count")
    op.drop_column("settlement_obligations", "calendar_version")
