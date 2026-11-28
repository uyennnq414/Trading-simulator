"""Add immutable simulation-session boundaries to simulation accounts."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0013_simulation_sessions"
down_revision = "0012_settlement_advance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "simulation_owners",
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("owner_id"),
    )
    op.create_table(
        "simulation_sessions",
        sa.Column("simulation_session_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("initial_cash_vnd", sa.BigInteger(), nullable=True),
        sa.Column("profile_id", sa.String(length=64), nullable=True),
        sa.Column("policy_version", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "initial_cash_vnd IS NULL OR initial_cash_vnd >= 0",
            name="ck_simulation_session_initial_cash",
        ),
        sa.CheckConstraint(
            "(status = 'ACTIVE' AND archived_at IS NULL) "
            "OR (status = 'ARCHIVED' AND archived_at IS NOT NULL)",
            name="ck_simulation_session_status_timestamps",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["simulation_owners.owner_id"]),
        sa.PrimaryKeyConstraint("simulation_session_id"),
        sa.UniqueConstraint(
            "owner_id", "idempotency_key", name="uq_simulation_session_reset_key"
        ),
        sa.UniqueConstraint(
            "simulation_session_id",
            "owner_id",
            name="uq_simulation_session_id_owner",
        ),
    )
    op.create_index(
        "ix_simulation_sessions_owner_id",
        "simulation_sessions",
        ["owner_id"],
    )
    op.create_index(
        "ix_simulation_sessions_owner_created",
        "simulation_sessions",
        ["owner_id", "created_at"],
    )
    op.create_index(
        "uq_simulation_sessions_active_owner",
        "simulation_sessions",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
        sqlite_where=sa.text("status = 'ACTIVE'"),
    )
    op.add_column(
        "simulation_accounts",
        sa.Column("simulation_session_id", sa.Uuid(), nullable=True),
    )

    connection = op.get_bind()
    accounts = sa.table(
        "simulation_accounts",
        sa.column("account_id", sa.Uuid()),
        sa.column("owner_id", sa.Uuid()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("simulation_session_id", sa.Uuid()),
    )
    owners = sa.table("simulation_owners", sa.column("owner_id", sa.Uuid()))
    sessions = sa.table(
        "simulation_sessions",
        sa.column("simulation_session_id", sa.Uuid()),
        sa.column("owner_id", sa.Uuid()),
        sa.column("status", sa.String(length=16)),
        sa.column("idempotency_key", sa.String(length=128)),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("archived_at", sa.DateTime(timezone=True)),
    )
    now = datetime.now(UTC)
    owner_sessions = {}
    account_rows = connection.execute(
        sa.select(accounts.c.account_id, accounts.c.owner_id, accounts.c.created_at)
    ).all()
    for account_id, owner_id, created_at in account_rows:
        if owner_id not in owner_sessions:
            simulation_session_id = uuid4()
            connection.execute(sa.insert(owners).values(owner_id=owner_id))
            connection.execute(
                sa.insert(sessions).values(
                    simulation_session_id=simulation_session_id,
                    owner_id=owner_id,
                    status="ARCHIVED",
                    idempotency_key=f"legacy:{owner_id}",
                    created_at=created_at or now,
                    archived_at=now,
                )
            )
            owner_sessions[owner_id] = simulation_session_id
        connection.execute(
            sa.update(accounts)
            .where(accounts.c.account_id == account_id)
            .values(simulation_session_id=owner_sessions[owner_id])
        )

    with op.batch_alter_table("simulation_accounts") as batch:
        batch.alter_column(
            "simulation_session_id",
            existing_type=sa.Uuid(),
            nullable=False,
        )
        batch.create_foreign_key(
            "fk_simulation_accounts_session_owner",
            "simulation_sessions",
            ["simulation_session_id", "owner_id"],
            ["simulation_session_id", "owner_id"],
        )
        batch.create_index(
            "ix_simulation_accounts_simulation_session_id",
            ["simulation_session_id"],
        )


def downgrade() -> None:
    raise RuntimeError(
        "Simulation session history is retained; downgrade would remove its ownership boundary."
    )
