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
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SimulationAccount(Base):
    __tablename__ = "simulation_accounts"

    account_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(Uuid, nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="VND")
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
    )

    quote_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_price: Mapped[int | None] = mapped_column(BigInteger)
    last_quantity: Mapped[int | None] = mapped_column(BigInteger)
    reference_price: Mapped[int | None] = mapped_column(BigInteger)
    bid_price: Mapped[int | None] = mapped_column(BigInteger)
    bid_quantity: Mapped[int | None] = mapped_column(BigInteger)
    ask_price: Mapped[int | None] = mapped_column(BigInteger)
    ask_quantity: Mapped[int | None] = mapped_column(BigInteger)
    change_percent: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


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


class OrderEvent(Base):
    __tablename__ = "order_events"

    event_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.order_id"), nullable=False, index=True)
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


class MarketLiquidityPool(Base):
    __tablename__ = "market_liquidity_pools"
    __table_args__ = (
        CheckConstraint(
            "observed_quantity >= 0 AND reserved_quantity >= 0 AND consumed_quantity >= 0 "
            "AND reserved_quantity + consumed_quantity <= observed_quantity",
            name="ck_liquidity_pool_quantities",
        ),
        Index("ix_liquidity_pool_symbol_observed", "symbol", "observed_at"),
    )

    pool_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    price: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    consumed_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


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
    __table_args__ = (UniqueConstraint("account_id", "symbol", name="uq_position_account_symbol"),)

    position_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    average_cost: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CashBalance(Base):
    """Mutable lookup projection; the append-only cash ledger remains the audit source."""

    __tablename__ = "cash_balances"

    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), primary_key=True
    )
    balance_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_vnd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CashLedgerEntry(Base):
    __tablename__ = "cash_ledger_entries"
    __table_args__ = (Index("ix_cash_ledger_account_created", "account_id", "created_at"),)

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
    __table_args__ = (Index("ix_securities_ledger_account_symbol", "account_id", "symbol"),)

    entry_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("simulation_accounts.account_id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(ForeignKey("securities.symbol"), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_type: Mapped[str] = mapped_column(String(48), nullable=False)
    reference_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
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
