from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, synonym

from trading_simulator.data.database.types import ExactDecimal


class Base(DeclarativeBase):
    pass


class SimulationOwner(Base):
    __tablename__ = "simulation_owners"

    owner_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SimulationSession(Base):
    __tablename__ = "simulation_sessions"
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_simulation_session_reset_key"),
        UniqueConstraint(
            "simulation_session_id",
            "owner_id",
            name="uq_simulation_session_id_owner",
        ),
        CheckConstraint(
            "initial_cash_vnd IS NULL OR initial_cash_vnd >= 0",
            name="ck_simulation_session_initial_cash",
        ),
        CheckConstraint(
            "(status = 'ACTIVE' AND archived_at IS NULL) "
            "OR (status = 'ARCHIVED' AND archived_at IS NOT NULL)",
            name="ck_simulation_session_status_timestamps",
        ),
        Index(
            "uq_simulation_sessions_active_owner",
            "owner_id",
            unique=True,
            sqlite_where=text("status = 'ACTIVE'"),
        ),
        Index("ix_simulation_sessions_owner_created", "owner_id", "created_at"),
    )

    simulation_session_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_owners.owner_id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    initial_cash_vnd: Mapped[int | None] = mapped_column(BigInteger)
    profile_id: Mapped[str | None] = mapped_column(String(64))
    policy_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SimulationAccount(Base):
    __tablename__ = "simulation_accounts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["simulation_session_id", "owner_id"],
            [
                "simulation_sessions.simulation_session_id",
                "simulation_sessions.owner_id",
            ],
            name="fk_simulation_accounts_session_owner",
        ),
    )

    account_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(Uuid, nullable=False, index=True)
    simulation_session_id: Mapped[UUID] = mapped_column(
        Uuid, nullable=False, index=True
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="VND")
    account_type: Mapped[str] = mapped_column(
        String(8), nullable=False, default="CASH", server_default="CASH"
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Security(Base):
    __tablename__ = "securities"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    security_type: Mapped[str] = mapped_column(String(32), nullable=False, default="EQUITY")
    # Added after revision 0018; deferred so base security reads remain compatible
    # until the separate database-upgrade step is approved and applied.
    sector_code: Mapped[str | None] = mapped_column(String(32), deferred=True)
    sector_name: Mapped[str | None] = mapped_column(String(128), deferred=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source_reference: Mapped[str | None] = mapped_column(String(512))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MarketQuote(Base):
    __tablename__ = "market_quotes"
    __table_args__ = (
        UniqueConstraint("symbol", "source", "observed_at", name="uq_market_quote_source_time"),
        Index("ix_market_quotes_symbol_time", "symbol", "observed_at"),
        Index("ix_market_quotes_close_lookup", "symbol", "source", "trading_date", "price_type"),
        CheckConstraint(
            "price_type IN ('UNKNOWN', 'REALTIME', 'OFFICIAL_CLOSE', 'POLICY_VALUATION')",
            name="ck_market_quote_price_type",
        ),
        CheckConstraint(
            "price_type != 'OFFICIAL_CLOSE' OR "
            "(trading_date IS NOT NULL AND confirmation_reference IS NOT NULL "
            "AND length(trim(confirmation_reference)) > 0)",
            name="ck_market_quote_close_confirmation",
        ),
    )

    quote_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trading_date: Mapped[date | None] = mapped_column(Date)
    price_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNKNOWN", server_default="UNKNOWN"
    )
    confirmation_reference: Mapped[str | None] = mapped_column(String(512))
    last_price: Mapped[int | None] = mapped_column(BigInteger)
    last_quantity: Mapped[int | None] = mapped_column(BigInteger)
    reference_price: Mapped[int | None] = mapped_column(BigInteger)
    bid_price: Mapped[int | None] = mapped_column(BigInteger)
    bid_quantity: Mapped[int | None] = mapped_column(BigInteger)
    ask_price: Mapped[int | None] = mapped_column(BigInteger)
    ask_quantity: Mapped[int | None] = mapped_column(BigInteger)
    change_percent: Mapped[Decimal | None] = mapped_column(ExactDecimal())
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class MarketIndexSnapshot(Base):
    __tablename__ = "market_index_snapshots"
    __table_args__ = (
        UniqueConstraint("index_code", "source", "observed_at", name="uq_market_index_source_time"),
        Index("ix_market_index_code_time", "index_code", "observed_at"),
        Index(
            "ix_market_index_close_lookup",
            "index_code",
            "source",
            "trading_date",
            "price_type",
        ),
        CheckConstraint(
            "price_type IN ('UNKNOWN', 'REALTIME', 'OFFICIAL_CLOSE', 'POLICY_VALUATION')",
            name="ck_market_index_price_type",
        ),
        CheckConstraint(
            "price_type != 'OFFICIAL_CLOSE' OR "
            "(trading_date IS NOT NULL AND confirmation_reference IS NOT NULL "
            "AND length(trim(confirmation_reference)) > 0)",
            name="ck_market_index_close_confirmation",
        ),
    )

    snapshot_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    index_code: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trading_date: Mapped[date | None] = mapped_column(Date)
    price_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNKNOWN", server_default="UNKNOWN"
    )
    confirmation_reference: Mapped[str | None] = mapped_column(String(512))
    value: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    change_points: Mapped[Decimal | None] = mapped_column(ExactDecimal())
    change_percent: Mapped[Decimal | None] = mapped_column(ExactDecimal())


class MarketDisplayCache(Base):
    """SSI display-only data and response manifests, isolated from execution tables."""

    __tablename__ = "market_display_cache"
    __table_args__ = (
        Index("ix_market_display_lookup", "source", "data_kind", "entity", "timeframe", "trading_date", "timestamp_raw"),
        Index("ix_market_display_refresh", "source", "data_kind", "updated_at"),
        CheckConstraint("source = 'SSI'", name="ck_market_display_source"),
    )
    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    data_kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    entity: Mapped[str] = mapped_column(String(128), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(16), primary_key=True, default="")
    timestamp_raw: Mapped[str] = mapped_column(String(64), primary_key=True, default="")
    trading_date: Mapped[date | None] = mapped_column(Date)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_status: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class MarketSnapshotReceipt(Base):
    __tablename__ = "market_snapshot_receipts"
    __table_args__ = (
        UniqueConstraint(
            "source", "symbol", "fingerprint", name="uq_market_snapshot_fingerprint"
        ),
        Index("ix_market_snapshot_source_symbol_time", "source", "symbol", "observed_at"),
    )

    receipt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_event_id: Mapped[str | None] = mapped_column(String(128))
    sequence: Mapped[int | None] = mapped_column(BigInteger)
    semantics: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MarketSnapshotAudit(Base):
    __tablename__ = "market_snapshot_audit"
    __table_args__ = (
        Index("ix_market_snapshot_audit_source_fingerprint", "source", "fingerprint"),
        Index("ix_market_snapshot_audit_symbol_created", "symbol", "created_at"),
        Index("ix_market_snapshot_audit_status_created", "status", "created_at"),
        Index("ix_market_snapshot_audit_scope_fingerprint", "source", "simulation_session_id", "fingerprint"),
    )

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id")
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_event_id: Mapped[str | None] = mapped_column(String(128))
    symbol: Mapped[str | None] = mapped_column(String(16))
    sequence: Mapped[int | None] = mapped_column(BigInteger)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    normalized_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MarketSnapshotState(Base):
    __tablename__ = "market_snapshot_states"
    __table_args__ = (Index("ix_market_snapshot_state_symbol", "symbol"),)

    source: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ScopedMarketSnapshotState(Base):
    __tablename__ = "scoped_market_snapshot_states"

    source: Mapped[str] = mapped_column(String(24), primary_key=True)
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), primary_key=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_orders_positive_quantity"),
        CheckConstraint(
            "executed_quantity >= 0 AND executed_quantity <= quantity",
            name="ck_orders_executed_quantity",
        ),
        Index("ix_orders_account_created", "account_id", "created_at"),
        Index("ix_orders_symbol_status", "symbol", "status"),
        Index(
            "ix_orders_book_priority",
            "symbol",
            "side",
            "status",
            "limit_price",
            "priority_timestamp",
            "sequence_number",
        ),
        Index("ix_orders_symbol_sequence", "symbol", "sequence_number"),
    )

    order_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    limit_price: Mapped[int | None] = mapped_column(BigInteger)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    executed_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="NEW")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    priority_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sequence_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    @property
    def cancelled_quantity(self) -> int:
        """Residual quantity canceled by a terminal cancel/expiry; no extra stored field."""
        return (
            self.quantity - self.executed_quantity
            if self.status in {"CANCELED", "EXPIRED"}
            else 0
        )

    @property
    def remaining_quantity(self) -> int:
        """Conserve order quantity: filled + canceled + remaining equals original."""
        return self.quantity - self.executed_quantity - self.cancelled_quantity


class OrderReservation(Base):
    __tablename__ = "order_reservations"
    __table_args__ = (
        CheckConstraint(
            "remaining_quantity >= 0 AND reserved_cash_vnd >= 0 "
            "AND reserved_margin_vnd >= 0 AND reserved_securities_quantity >= 0 "
            "AND fee_reserved_vnd >= 0 AND fee_incurred_vnd >= 0",
            name="ck_order_reservation_nonnegative",
        ),
        UniqueConstraint("idempotency_key", name="uq_order_reservation_idempotency"),
        Index("ix_order_reservations_account_status", "account_id", "status"),
    )

    order_id: Mapped[UUID] = mapped_column(
        ForeignKey("orders.order_id"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    reserve_price_vnd: Mapped[int | None] = mapped_column(BigInteger)
    remaining_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_cash_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_margin_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_securities_quantity: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    fee_reserved_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    fee_incurred_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OrderEvent(Base):
    __tablename__ = "order_events"
    __table_args__ = (
        Index("ix_order_events_idempotency_key", "idempotency_key", unique=True),
    )

    event_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.order_id"), nullable=False, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class Execution(Base):
    __tablename__ = "executions"
    __table_args__ = (Index("ix_executions_account_time", "account_id", "executed_at"),)

    execution_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.order_id"), nullable=False, index=True)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    liquidity_pool_id: Mapped[UUID | None] = mapped_column(Uuid)
    profile_id: Mapped[str | None] = mapped_column(String(64))
    policy_version: Mapped[str | None] = mapped_column(String(32))


class PositionEpisode(Base):
    __tablename__ = "position_episodes"
    __table_args__ = (
        CheckConstraint("status IN ('OPEN', 'CLOSED', 'VOIDED')", name="ck_position_episode_status"),
        CheckConstraint("outcome IS NULL OR outcome IN ('WIN', 'LOSS', 'BREAKEVEN')", name="ck_position_episode_outcome"),
        CheckConstraint("realized_pnl_vnd IS NOT NULL", name="ck_position_episode_pnl_present"),
        Index(
            "uq_position_episode_open_scope",
            "simulation_session_id", "account_id", "source", "symbol",
            unique=True,
            sqlite_where=text("status = 'OPEN'"),
        ),
        Index("ix_position_episode_scope_closed", "account_id", "source", "closed_at"),
    )

    episode_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str | None] = mapped_column(String(16))
    history_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    opening_execution_id: Mapped[UUID] = mapped_column(ForeignKey("executions.execution_id"), nullable=False)
    closing_execution_id: Mapped[UUID | None] = mapped_column(ForeignKey("executions.execution_id"))
    economic_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    realized_pnl_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reversal_reference: Mapped[UUID | None] = mapped_column(ForeignKey("ledger_journals.journal_id"))


class ExecutionEpisodeLink(Base):
    __tablename__ = "execution_episode_links"

    execution_id: Mapped[UUID] = mapped_column(
        ForeignKey("executions.execution_id"), primary_key=True
    )
    episode_id: Mapped[UUID] = mapped_column(
        ForeignKey("position_episodes.episode_id"), nullable=False, index=True
    )
    reversed_by_journal_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ledger_journals.journal_id")
    )


class ExecutionAccounting(Base):
    __tablename__ = "execution_accounting"
    __table_args__ = (
        Index("ix_execution_accounting_session_time", "simulation_session_id", "executed_at"),
        Index("ix_execution_accounting_scope_symbol", "account_id", "source", "symbol", "executed_at"),
        CheckConstraint("quantity > 0", name="ck_execution_accounting_quantity"),
    )

    execution_id: Mapped[UUID] = mapped_column(
        ForeignKey("executions.execution_id"), primary_key=True
    )
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gross_value_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    buy_fee_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sell_fee_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    sell_tax_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cogs_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    realized_pnl_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    remaining_cost_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    economic_quantity_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    journal_id: Mapped[UUID] = mapped_column(ForeignKey("ledger_journals.journal_id"), nullable=False)
    reversed_by_journal_id: Mapped[UUID | None] = mapped_column(ForeignKey("ledger_journals.journal_id"))
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ConditionalOrderRecord(Base):
    __tablename__ = "conditional_orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_conditional_orders_quantity"),
        CheckConstraint(
            "status IN ('ACTIVE', 'TRIGGERED', 'CANCELLED', 'EXPIRED', 'REJECTED')",
            name="ck_conditional_orders_status",
        ),
        CheckConstraint(
            "condition_type IN ('STOP_LOSS', 'TAKE_PROFIT', 'TRAILING_STOP')",
            name="ck_conditional_orders_condition_type",
        ),
        CheckConstraint(
            "time_in_force IN ('GTC', 'GTD')",
            name="ck_conditional_orders_time_in_force",
        ),
        CheckConstraint(
            "(time_in_force = 'GTC' AND expires_at IS NULL) OR "
            "(time_in_force = 'GTD' AND expires_at IS NOT NULL)",
            name="ck_conditional_orders_expiry",
        ),
        UniqueConstraint("idempotency_key", name="uq_conditional_order_idempotency"),
        Index(
            "ix_conditional_orders_session_symbol_status",
            "simulation_session_id",
            "symbol",
            "status",
        ),
        Index(
            "ix_conditional_orders_account_created",
            "account_id",
            "created_at",
            "conditional_id",
        ),
        Index("ix_conditional_orders_oco_group", "oco_group_id", "status"),
        Index(
            "ix_conditional_orders_expiry",
            "simulation_session_id",
            "account_id",
            "status",
            "time_in_force",
            "expires_at",
        ),
    )

    conditional_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    condition_type: Mapped[str] = mapped_column(String(24), nullable=False)
    trigger_price: Mapped[Decimal | None] = mapped_column(ExactDecimal())
    trailing_rate: Mapped[Decimal | None] = mapped_column(ExactDecimal())
    highest_price: Mapped[Decimal | None] = mapped_column(ExactDecimal())
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    limit_price: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    time_in_force: Mapped[str] = mapped_column(String(3), nullable=False, default="GTC")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    market_data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    oco_group_id: Mapped[UUID | None] = mapped_column(Uuid)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_source_event_id: Mapped[str | None] = mapped_column(String(128))
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_event_id: Mapped[str | None] = mapped_column(String(128))
    reason: Mapped[str | None] = mapped_column(Text)
    oms_order_id: Mapped[UUID | None] = mapped_column(ForeignKey("orders.order_id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ConditionalOrderEventReceipt(Base):
    __tablename__ = "conditional_order_event_receipts"
    __table_args__ = (
        UniqueConstraint(
            "simulation_session_id",
            "market_data_source",
            "symbol",
            "source_event_id",
            name="uq_conditional_market_event",
        ),
        Index(
            "ix_conditional_event_session_symbol_time",
            "simulation_session_id",
            "symbol",
            "observed_at",
        ),
    )

    receipt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), nullable=False
    )
    market_data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MarketLiquidityPool(Base):
    __tablename__ = "market_liquidity_pools"
    __table_args__ = (
        CheckConstraint(
            "observed_quantity >= 0 AND reserved_quantity >= 0 AND consumed_quantity >= 0 "
            "AND reserved_quantity + consumed_quantity <= observed_quantity",
            name="ck_liquidity_pool_quantities",
        ),
        Index("ix_liquidity_pool_symbol_observed", "symbol", "observed_at"),
        Index("uq_liquidity_pool_scope_level", "source", "simulation_session_id",
              "symbol", "side", "price", unique=True,
              sqlite_where=text("simulation_session_id IS NOT NULL")),
        UniqueConstraint(
            "source", "symbol", "side", "price", "source_event_id",
            name="uq_liquidity_snapshot_level",
        ),
    )

    pool_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id")
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="FAKE")
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    consumed_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_event_id: Mapped[str | None] = mapped_column(String(128))
    needs_reconciliation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class LiquidityReservationRecord(Base):
    __tablename__ = "liquidity_reservations"
    __table_args__ = (
        CheckConstraint(
            "original_quantity > 0 AND remaining_quantity >= 0 "
            "AND remaining_quantity <= original_quantity",
            name="ck_liquidity_reservation_quantities",
        ),
        Index("ix_liquidity_reservations_pool_status", "pool_id", "status"),
    )

    reservation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    pool_id: Mapped[UUID] = mapped_column(
        ForeignKey("market_liquidity_pools.pool_id"), nullable=False, index=True
    )
    original_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    remaining_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class LiquidityConsumption(Base):
    __tablename__ = "liquidity_consumptions"

    consumption_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    pool_id: Mapped[UUID] = mapped_column(
        ForeignKey("market_liquidity_pools.pool_id"), nullable=False, index=True
    )
    execution_id: Mapped[UUID] = mapped_column(
        ForeignKey("executions.execution_id"), nullable=False, unique=True, index=True
    )
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PortfolioPosition(Base):
    __tablename__ = "portfolio_positions"
    __table_args__ = (
        UniqueConstraint("account_id", "symbol", name="uq_position_account_symbol"),
        CheckConstraint(
            "quantity >= 0 AND pending_quantity >= 0 AND reserved_quantity >= 0 "
            "AND pending_delivery_quantity >= 0 "
            "AND reserved_quantity <= quantity + pending_quantity",
            name="ck_portfolio_position_quantities",
        ),
    )

    position_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    pending_quantity: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    pending_delivery_quantity: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    reserved_quantity: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    average_cost: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CashBalance(Base):
    """Mutable lookup projection; the append-only cash ledger remains the audit source."""

    __tablename__ = "cash_balances"
    __table_args__ = (
        CheckConstraint(
            "balance_vnd >= 0 AND reserved_vnd >= 0 AND order_reserved_vnd >= 0 "
            "AND reserved_vnd + order_reserved_vnd <= balance_vnd "
            "AND margin_debt_vnd >= 0 AND reserved_margin_vnd >= 0 "
            "AND order_reserved_margin_vnd >= 0",
            name="ck_cash_balance_nonnegative_and_reserved",
        ),
    )

    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), primary_key=True
    )
    balance_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    order_reserved_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    margin_debt_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    reserved_margin_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    order_reserved_margin_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PortfolioSnapshot(Base):
    __tablename__ = "portfolio_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "idempotency_key", name="uq_portfolio_snapshot_idempotency"
        ),
        CheckConstraint(
            "nav_vnd = total_assets_vnd - total_liabilities_vnd",
            name="ck_portfolio_snapshot_nav",
        ),
        Index(
            "ix_portfolio_snapshots_account_time_id",
            "account_id",
            "snapshot_at",
            "snapshot_id",
        ),
        CheckConstraint(
            "snapshot_type IN ('UNKNOWN', 'INTRADAY', 'EOD')",
            name="ck_portfolio_snapshot_type",
        ),
        CheckConstraint(
            "quality_status IN ('VALID', 'INVALID', 'UNKNOWN')",
            name="ck_portfolio_snapshot_quality",
        ),
        CheckConstraint(
            "snapshot_type != 'EOD' OR trading_date IS NOT NULL",
            name="ck_portfolio_snapshot_eod_date",
        ),
        CheckConstraint(
            "supersedes_snapshot_id IS NULL OR snapshot_type = 'EOD'",
            name="ck_portfolio_snapshot_correction_type",
        ),
        CheckConstraint(
            "(supersedes_snapshot_id IS NULL AND correction_reason IS NULL "
            "AND corrected_at IS NULL AND correction_audit_id IS NULL) OR "
            "(supersedes_snapshot_id IS NOT NULL AND correction_reason IS NOT NULL "
            "AND corrected_at IS NOT NULL AND correction_audit_id IS NOT NULL)",
            name="ck_portfolio_snapshot_correction_fields",
        ),
        UniqueConstraint("correction_audit_id", name="uq_portfolio_snapshot_correction_audit"),
        Index("ix_portfolio_snapshot_supersedes", "supersedes_snapshot_id"),
        Index(
            "uq_portfolio_snapshot_eod_day",
            "account_id",
            "source",
            "trading_date",
            unique=True,
            sqlite_where=text("snapshot_type = 'EOD' AND quality_status = 'VALID'"),
        ),
        Index(
            "ix_portfolio_snapshot_eod_history",
            "account_id",
            "trading_date",
            "snapshot_type",
            "quality_status",
        ),
    )

    snapshot_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    snapshot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    snapshot_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="INTRADAY", server_default="UNKNOWN"
    )
    trading_date: Mapped[date | None] = mapped_column(Date)
    quality_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="VALID", server_default="UNKNOWN"
    )
    supersedes_snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("portfolio_snapshots.snapshot_id")
    )
    correction_reason: Mapped[str | None] = mapped_column(Text)
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    correction_audit_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("portfolio_snapshot_quality_audits.audit_id")
    )
    cash_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    securities_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    receivables_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payables_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    margin_debt_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cash_advance_liability_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_assets_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_liabilities_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    nav_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    positions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)


class EODSnapshotRun(Base):
    __tablename__ = "eod_snapshot_runs"
    __table_args__ = (
        UniqueConstraint(
            "simulation_session_id",
            "account_id",
            "source",
            "trading_date",
            name="uq_eod_snapshot_run_scope_day",
        ),
        CheckConstraint(
            "status IN ('EOD_PENDING', 'COMPLETE', 'UNAVAILABLE', 'NOT_APPLICABLE')",
            name="ck_eod_snapshot_run_status",
        ),
        Index(
            "ix_eod_snapshot_runs_pending",
            "status",
            "last_attempt_at",
            "trading_date",
            "run_id",
        ),
    )

    run_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    simulation_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_sessions.simulation_session_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="EOD_PENDING")
    reason: Mapped[str | None] = mapped_column(Text)
    snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("portfolio_snapshots.snapshot_id")
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MarketClosePrice(Base):
    __tablename__ = "market_close_prices"
    __table_args__ = (
        CheckConstraint("close_price_vnd > 0", name="ck_market_close_price_positive"),
        CheckConstraint(
            "price_basis IN ('OFFICIAL_CLOSE', 'POLICY_VALUATION')",
            name="ck_market_close_price_basis",
        ),
        UniqueConstraint(
            "source", "symbol", "trading_date", name="uq_market_close_source_symbol_day"
        ),
        Index("ix_market_close_source_day_symbol", "source", "trading_date", "symbol"),
        CheckConstraint(
            "price_type IN ('UNKNOWN', 'REALTIME', 'OFFICIAL_CLOSE', 'POLICY_VALUATION')",
            name="ck_market_close_price_type",
        ),
        CheckConstraint(
            "price_type != 'OFFICIAL_CLOSE' OR "
            "(confirmation_reference IS NOT NULL AND length(trim(confirmation_reference)) > 0)",
            name="ck_market_close_confirmation",
        ),
    )

    close_price_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False)
    close_price_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    price_basis: Mapped[str] = mapped_column(String(24), nullable=False)
    price_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNKNOWN", server_default="UNKNOWN"
    )
    confirmation_reference: Mapped[str | None] = mapped_column(String(512))
    policy_version: Mapped[str | None] = mapped_column(String(32))
    source_reference: Mapped[str] = mapped_column(Text, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(128), nullable=False)


class MarketSessionStatusObservation(Base):
    __tablename__ = "market_session_status_observations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('OPEN', 'CLOSED')",
            name="ck_market_session_status",
        ),
        UniqueConstraint(
            "exchange", "source", "trading_date", "source_event_id",
            name="uq_market_session_status_event",
        ),
        Index(
            "ix_market_session_status_day",
            "exchange", "source", "trading_date", "status", "observed_at",
        ),
    )

    observation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(128), nullable=False)


class PortfolioSnapshotQualityAudit(Base):
    __tablename__ = "portfolio_snapshot_quality_audits"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_snapshot_quality_audit_idempotency"),
        Index("ix_snapshot_quality_audit_snapshot", "snapshot_id", "created_at"),
    )

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    snapshot_id: Mapped[UUID] = mapped_column(
        ForeignKey("portfolio_snapshots.snapshot_id"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LedgerJournal(Base):
    __tablename__ = "ledger_journals"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_ledger_journals_idempotency"),
        UniqueConstraint("reversal_of", name="uq_ledger_journal_reversal"),
        Index("ix_ledger_journals_account_created", "account_id", "created_at"),
        Index("ix_ledger_journals_reference", "reference_type", "reference_id"),
    )

    journal_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    reference_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    reversal_of: Mapped[UUID | None] = mapped_column(ForeignKey("ledger_journals.journal_id"))
    original_journal_entry_id = synonym("reversal_of")
    reversal_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="POSTED", server_default="POSTED")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LedgerPosting(Base):
    __tablename__ = "ledger_postings"
    __table_args__ = (
        CheckConstraint(
            "debit_vnd >= 0 AND credit_vnd >= 0 "
            "AND ((debit_vnd = 0 AND credit_vnd > 0) "
            "OR (credit_vnd = 0 AND debit_vnd > 0))",
            name="ck_ledger_posting_single_positive_side",
        ),
        Index("ix_ledger_postings_journal", "journal_id"),
    )

    posting_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    journal_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_journals.journal_id"), nullable=False
    )
    account_code: Mapped[str] = mapped_column(String(64), nullable=False)
    debit_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    credit_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


class LedgerReversalAudit(Base):
    __tablename__ = "ledger_reversal_audits"
    __table_args__ = (
        UniqueConstraint("original_journal_entry_id", name="uq_ledger_reversal_audit_original"),
        UniqueConstraint("reversal_journal_id", name="uq_ledger_reversal_audit_reversal"),
        UniqueConstraint("idempotency_key", name="uq_ledger_reversal_audit_idempotency"),
    )

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    original_journal_entry_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_journals.journal_id"), nullable=False, index=True
    )
    reversal_journal_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_journals.journal_id"), nullable=False, index=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_reference: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RiskAssessment(Base):
    __tablename__ = "risk_assessments"
    __table_args__ = (
        CheckConstraint(
            "eligible_collateral_vnd >= 0 AND debt_vnd >= 0",
            name="ck_risk_assessment_amounts",
        ),
        UniqueConstraint(
            "reference_type", "reference_id", name="uq_risk_assessment_reference"
        ),
        Index("ix_risk_assessments_account_time", "account_id", "assessed_at"),
    )

    assessment_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    reference_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    eligible_collateral_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    debt_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    margin_ratio: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    assessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)


class SettlementObligation(Base):
    __tablename__ = "settlement_obligations"
    __table_args__ = (
        CheckConstraint(
            "quantity > 0 AND gross_value_vnd >= 0 AND fee_vnd >= 0 AND tax_vnd >= 0 "
            "AND net_value_vnd >= 0 AND cash_funded_vnd >= 0 AND margin_funded_vnd >= 0",
            name="ck_settlement_obligation_amounts",
        ),
        UniqueConstraint("execution_id", name="uq_settlement_execution"),
        UniqueConstraint("idempotency_key", name="uq_settlement_obligation_idempotency"),
        Index("ix_settlement_due_status", "due_date", "status"),
    )

    settlement_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(
        ForeignKey("executions.execution_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gross_value_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tax_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    net_value_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    realized_pnl_vnd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    cost_basis_recorded_at_execution: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    cash_funded_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    margin_funded_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    calendar_version: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SettlementAudit(Base):
    __tablename__ = "settlement_audits"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_settlement_audit_idempotency"),
        Index("ix_settlement_audits_settlement_time", "settlement_id", "occurred_at"),
    )

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    settlement_id: Mapped[UUID] = mapped_column(
        ForeignKey("settlement_obligations.settlement_id"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason: Mapped[str | None] = mapped_column(Text)
    calendar_version: Mapped[str | None] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CashAdvance(Base):
    __tablename__ = "cash_advances"
    __table_args__ = (
        CheckConstraint("amount_vnd > 0", name="ck_cash_advance_positive_amount"),
        UniqueConstraint("idempotency_key", name="uq_cash_advance_idempotency"),
        Index("ix_cash_advances_settlement_status", "settlement_id", "status"),
    )

    advance_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    settlement_id: Mapped[UUID] = mapped_column(
        ForeignKey("settlement_obligations.settlement_id"), nullable=False
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    amount_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    days_used: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    credited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CashAdvanceAudit(Base):
    __tablename__ = "cash_advance_audits"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_cash_advance_audit_key"),)

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    advance_id: Mapped[UUID] = mapped_column(
        ForeignKey("cash_advances.advance_id"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CashLedgerEntry(Base):
    __tablename__ = "cash_ledger_entries"
    __table_args__ = (
        Index("ix_cash_ledger_account_created", "account_id", "created_at"),
        UniqueConstraint("reversal_of", name="uq_cash_ledger_reversal"),
    )

    entry_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    amount_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_type: Mapped[str] = mapped_column(String(48), nullable=False)
    reference_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    reversal_of: Mapped[UUID | None] = mapped_column(ForeignKey("cash_ledger_entries.entry_id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SecuritiesLedgerEntry(Base):
    __tablename__ = "securities_ledger_entries"
    __table_args__ = (
        Index("ix_securities_ledger_account_symbol", "account_id", "symbol"),
        UniqueConstraint("reversal_of", name="uq_securities_ledger_reversal"),
    )

    entry_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_type: Mapped[str] = mapped_column(String(48), nullable=False)
    reference_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    reversal_of: Mapped[UUID | None] = mapped_column(
        ForeignKey("securities_ledger_entries.entry_id")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CorporateAction(Base):
    __tablename__ = "corporate_actions"
    __table_args__ = (Index("ix_corporate_actions_symbol_effective", "symbol", "effective_date"),)

    corporate_action_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(String(48), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    record_date: Mapped[date | None] = mapped_column(Date)
    payment_date: Mapped[date | None] = mapped_column(Date)
    terms: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    source_reference: Mapped[str | None] = mapped_column(String(512))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)


class SystemConfig(Base):
    __tablename__ = "system_configs"
    __table_args__ = (
        UniqueConstraint("config_key", "config_version", name="uq_system_config_version"),
        Index("ix_system_config_effective", "effective_from", "effective_to"),
    )

    config_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    config_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ModuleConfig(Base):
    __tablename__ = "module_configs"
    __table_args__ = (
        UniqueConstraint("module_name", "config_version", name="uq_module_config_version"),
        Index("ix_module_config_effective", "effective_from", "effective_to"),
    )

    config_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    module_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)


class RiskLimitConfig(Base):
    __tablename__ = "risk_limit_configs"
    __table_args__ = (Index("ix_risk_limits_effective", "effective_from", "effective_to"),)

    risk_limit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    limits: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)


class ExchangeRuleConfig(Base):
    __tablename__ = "exchange_rule_configs"
    __table_args__ = (
        UniqueConstraint(
            "exchange", "rule_type", "config_version", name="uq_exchange_rule_version"
        ),
        Index("ix_exchange_rules_effective", "effective_from", "effective_to"),
    )

    rule_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    security_type: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_type: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)


class BrokerMarginProfile(Base):
    __tablename__ = "broker_margin_profiles"
    __table_args__ = (Index("ix_broker_margin_effective", "effective_from", "effective_to"),)

    profile_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    profile_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    parameters: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)


class TradingLimitConfig(Base):
    __tablename__ = "trading_limit_configs"
    __table_args__ = (Index("ix_trading_limits_effective", "effective_from", "effective_to"),)

    limit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    limits: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    effective_to: Mapped[date | None] = mapped_column(Date, index=True)
    source_reference: Mapped[str | None] = mapped_column(Text)


class ConfigVersionHistory(Base):
    __tablename__ = "config_version_history"

    history_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    config_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    config_version: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_by: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    change_summary: Mapped[str] = mapped_column(Text, nullable=False)
    previous_value: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    new_value: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )


class EventOutbox(Base):
    __tablename__ = "event_outbox"

    event_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    aggregate_id: Mapped[UUID] = mapped_column(Uuid, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class MarketEventReceipt(Base):
    __tablename__ = "market_event_receipts"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "event_type",
            "scope_key",
            "source_event_id",
            name="uq_market_event_receipt_identity",
        ),
        Index(
            "ix_market_event_receipt_scope_time",
            "source",
            "event_type",
            "scope_key",
            "observed_at",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSED', 'QUARANTINED')",
            name="ck_market_event_receipt_status",
        ),
    )

    receipt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Base):
    __tablename__ = "audit_logs"

    audit_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    actor_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    action: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(128), index=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )


class SSICredential(Base):
    __tablename__ = "ssi_credentials"

    credential_id: Mapped[str] = mapped_column(String(16), primary_key=True, default="ssi")
    consumer_id_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    consumer_secret_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    private_key_path_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OrderViewState(Base):
    """Display-only state of an order (hidden from the active order book).

    Hiding never deletes or modifies the order, its events, executions, ledger or
    analytics; it only filters the default order-book view (migration 0030).
    """

    __tablename__ = "order_view_states"
    __table_args__ = (Index("ix_order_view_states_account_hidden", "account_id", "hidden_at"),)

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.order_id"), primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("simulation_accounts.account_id"), nullable=False)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class NotificationState(Base):
    """Read/dismiss state of a derived order notification (migration 0030).

    Notifications themselves are derived from committed order events, rejected-order
    records, executions and settlement obligations; this table stores only the
    per-account display state, keyed by the stable notification key.
    """

    __tablename__ = "notification_states"
    __table_args__ = (Index("ix_notification_states_account_source", "account_id", "source"),)

    account_id: Mapped[UUID] = mapped_column(ForeignKey("simulation_accounts.account_id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    notification_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
