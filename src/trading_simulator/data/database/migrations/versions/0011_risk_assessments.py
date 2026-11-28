"""Persist margin risk assessments after settlement."""

import sqlalchemy as sa
from alembic import op

revision = "0011_risk_assessments"
down_revision = "0010_policy_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "risk_assessments",
        sa.Column("assessment_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("reference_type", sa.String(length=32), nullable=False),
        sa.Column("reference_id", sa.Uuid(), nullable=False),
        sa.Column("eligible_collateral_vnd", sa.BigInteger(), nullable=False),
        sa.Column("debt_vnd", sa.BigInteger(), nullable=False),
        sa.Column("margin_ratio", sa.Numeric(18, 8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("assessed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.CheckConstraint(
            "eligible_collateral_vnd >= 0 AND debt_vnd >= 0",
            name="ck_risk_assessment_amounts",
        ),
        sa.ForeignKeyConstraint(["account_id"], ["simulation_accounts.account_id"]),
        sa.PrimaryKeyConstraint("assessment_id"),
        sa.UniqueConstraint(
            "reference_type",
            "reference_id",
            name="uq_risk_assessment_reference",
        ),
    )
    op.create_index("ix_risk_assessments_account_id", "risk_assessments", ["account_id"])
    op.create_index(
        "ix_risk_assessments_account_time",
        "risk_assessments",
        ["account_id", "assessed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_risk_assessments_account_time", table_name="risk_assessments")
    op.drop_index("ix_risk_assessments_account_id", table_name="risk_assessments")
    op.drop_table("risk_assessments")
