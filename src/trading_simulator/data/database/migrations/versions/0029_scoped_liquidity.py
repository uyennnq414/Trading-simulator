"""Isolate durable matching liquidity by source and simulation session."""

import sqlalchemy as sa
from alembic import op

revision = "0029_scoped_liquidity"
down_revision = "0028_market_display_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite supports nullable inline references without copying the existing tables.
    op.execute(
        "ALTER TABLE market_liquidity_pools ADD COLUMN simulation_session_id "
        "CHAR(32) REFERENCES simulation_sessions(simulation_session_id)"
    )
    op.execute(
        "ALTER TABLE market_snapshot_audit ADD COLUMN simulation_session_id "
        "CHAR(32) REFERENCES simulation_sessions(simulation_session_id)"
    )
    op.create_index(
        "uq_liquidity_pool_scope_level", "market_liquidity_pools",
        ["source", "simulation_session_id", "symbol", "side", "price"],
        unique=True, sqlite_where=sa.text("simulation_session_id IS NOT NULL"),
    )
    op.create_index(
        "ix_market_snapshot_audit_scope_fingerprint", "market_snapshot_audit",
        ["source", "simulation_session_id", "fingerprint"],
    )
    op.create_table(
        "scoped_market_snapshot_states",
        sa.Column("source", sa.String(24), primary_key=True),
        sa.Column("simulation_session_id", sa.Uuid(), sa.ForeignKey(
            "simulation_sessions.simulation_session_id"), primary_key=True),
        sa.Column("symbol", sa.String(16), sa.ForeignKey("securities.symbol"), primary_key=True),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.Column("last_fingerprint", sa.String(64), nullable=False),
        sa.Column("last_observed_at", sa.DateTime(timezone=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    db = op.get_bind()
    for table in ("scoped_market_snapshot_states", "market_snapshot_audit", "market_liquidity_pools"):
        if db.execute(sa.text(
            f"SELECT 1 FROM {table} WHERE simulation_session_id IS NOT NULL LIMIT 1"
        )).first():
            raise RuntimeError("Cannot downgrade while session-scoped liquidity records exist.")
    op.drop_table("scoped_market_snapshot_states")
    op.drop_index("ix_market_snapshot_audit_scope_fingerprint", table_name="market_snapshot_audit")
    op.drop_index("uq_liquidity_pool_scope_level", table_name="market_liquidity_pools")
    op.drop_column("market_snapshot_audit", "simulation_session_id")
    op.drop_column("market_liquidity_pools", "simulation_session_id")
