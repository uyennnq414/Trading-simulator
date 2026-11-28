"""Protect cash and securities ledger history from UPDATE/DELETE."""

from alembic import op

revision = "0007_ledger_immutability"
down_revision = "0006_source_snapshots"
branch_labels = None
depends_on = None

_LEDGER_TABLES = ("cash_ledger_entries", "securities_ledger_entries")


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            """
            CREATE FUNCTION reject_ledger_mutation() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'ledger rows are append-only; insert a reversal instead'
                    USING ERRCODE = '55000';
            END;
            $$ LANGUAGE plpgsql
            """
        )
        for table in _LEDGER_TABLES:
            op.execute(
                f"""
                CREATE TRIGGER {table}_append_only
                BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION reject_ledger_mutation()
                """
            )
    elif dialect == "sqlite":
        for table in _LEDGER_TABLES:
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
        for table in _LEDGER_TABLES:
            op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
        op.execute("DROP FUNCTION reject_ledger_mutation()")
    elif dialect == "sqlite":
        for table in _LEDGER_TABLES:
            op.execute(f"DROP TRIGGER {table}_reject_delete")
            op.execute(f"DROP TRIGGER {table}_reject_update")
    else:
        raise RuntimeError(f"Ledger immutability is unsupported for database dialect {dialect!r}.")
