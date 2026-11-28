import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from trading_simulator.api.ssi.client import RealSSIAdapter
from trading_simulator.api.ssi.exceptions import SSIConfigurationError
from trading_simulator.api.ssi.websocket_client import SSIWebSocketClient
from trading_simulator.api.routes.analytics_routes import router as analytics_router
from trading_simulator.api.routes.market_routes import router as market_router, synchronize_market_display
from trading_simulator.api.routes.portfolio_routes import router as portfolio_router
from trading_simulator.api.routes.simulation_routes import router as simulation_router
from trading_simulator.api.routes.trading_routes import router as trading_router
from trading_simulator.app.pages.settings import router as settings_router
from trading_simulator.config.logging_config import configure_logging
from trading_simulator.config.settings import ConfigError, get_settings
from trading_simulator.data.database.connection import SessionFactory
from trading_simulator.services.settlement_scheduler import SettlementScheduler
from trading_simulator.services.simulation_session_service import SimulationSessionService
from trading_simulator.services.ssi_credential_service import SSICredentialService
from trading_simulator.services.shared_runtime import SharedRuntime
from trading_simulator.data.ingestion.data_scheduler import DataScheduler
from trading_simulator.data.ingestion.historical_data_loader import (
    HISTORICAL_SOURCE, HistoricalDataLoader, SQLiteMarketDataAdapter,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    read_only_startup = not settings.simulation_mode or os.getenv("TRADING_SIMULATOR_READ_ONLY_STARTUP", "").strip().casefold() in {
        "1",
        "true",
        "yes",
    }
    configure_logging(settings.log_level, settings.log_file)
    market_files = HistoricalDataLoader()
    historical = settings.market_data_source == HISTORICAL_SOURCE
    app.state.historical_adapter = None
    if historical:
        as_of = datetime.fromisoformat(settings.historical_as_of) if settings.historical_as_of else None
        app.state.historical_adapter = SQLiteMarketDataAdapter(market_files, as_of)

    try:
        with SessionFactory() as session:
            revision = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
    except SQLAlchemyError:
        revision = None
    # 0030 only adds display-state tables; business writes work on 0029 as well.
    schema_ready = revision in {"0029_scoped_liquidity", "0030_order_view_notification_state"}
    app.state.view_state_ready = revision == "0030_order_view_notification_state"
    if not schema_ready:
        read_only_startup = True
        logging.getLogger(__name__).warning("SCHEMA_UPGRADE_REQUIRED")
    switch_key = os.getenv("TRADING_SIMULATOR_CONFIRM_SWITCH")
    if historical and not read_only_startup and not switch_key:
        adapter = app.state.historical_adapter
        with SessionFactory() as session:
            try:
                service = SimulationSessionService(session, clock=adapter.now)
                active = service.active_for_source(HISTORICAL_SOURCE)
                if active is None or active.created_at.replace(
                    tzinfo=active.created_at.tzinfo or UTC,
                ) != adapter.opens_at:
                    read_only_startup = True
                else:
                    checkpoint = service.historical_checkpoint(active.simulation_session_id)
                    if checkpoint is not None:
                        adapter.restore_checkpoint(checkpoint)
            except (ConfigError, SQLAlchemyError, ValueError):
                read_only_startup = True
                logging.getLogger(__name__).warning("HISTORICAL_SCOPE_RESUME_UNAVAILABLE")
    if switch_key and not read_only_startup:
        clock = app.state.historical_adapter.now if historical else lambda: datetime.now(UTC)
        with SessionFactory() as session:
            service = SimulationSessionService(session, clock=clock)
            previous = None
            if historical:
                try:
                    previous = service.active_for_source(HISTORICAL_SOURCE)
                except ConfigError as exc:
                    if str(exc) != "ACTIVE_SESSION_OWNER_CONTEXT_REQUIRED":
                        raise
                    read_only_startup = True
                    logging.getLogger(__name__).warning(
                        "HISTORICAL_SWITCH_REQUIRES_UNAMBIGUOUS_OWNER",
                    )
            if previous is None and not read_only_startup:
                try:
                    previous = service.single_active()
                except ConfigError as exc:
                    if not historical or str(exc) != "ACTIVE_SESSION_OWNER_CONTEXT_REQUIRED":
                        raise
                    logging.getLogger(__name__).info(
                        "Creating an independent historical session; other active owners are preserved.",
                    )
            session.rollback()
            if not read_only_startup:
                service.reset(
                    previous.owner_id if previous else uuid4(),
                    idempotency_key=f"demo-switch:{switch_key}",
                    profile_id=HISTORICAL_SOURCE if historical else "SSI",
                )
    if not read_only_startup and os.getenv("TRADING_SIMULATOR_INITIALIZE_SSI_SESSION") == "1":
        if settings.simulation_mode and settings.market_data_source == "SSI":
            try:
                with SessionFactory() as session:
                    created = SimulationSessionService(session).ensure_ssi_cash()
                logging.getLogger(__name__).info(
                    "SSI CASH startup account %s", "created" if created else "reused"
                )
            except (ConfigError, SQLAlchemyError) as exc:
                logging.getLogger(__name__).warning(
                    "SSI CASH startup account unavailable (%s)", type(exc).__name__
                )
        else:
            logging.getLogger(__name__).warning("SSI CASH startup requires simulation mode and SSI")
    runtime = SharedRuntime(SessionFactory, read_only=read_only_startup, vn30=market_files.constituents)
    ssi_adapter = None
    ssi_stream = None
    if settings.market_data_source == "SSI":
        try:
            credentials = SSICredentialService(settings).resolve()
            ssi_stream = SSIWebSocketClient(settings, credentials, runtime)
            ssi_adapter = RealSSIAdapter(settings, authentication=ssi_stream)
        except (ConfigError, SSIConfigurationError):
            ssi_stream = None
            logging.getLogger(__name__).warning("SSI Market Data unavailable, serving local data")
    app.state.shared_runtime = runtime
    app.state.ssi_adapter = ssi_adapter
    app.state.ssi_stream = ssi_stream
    app.state.read_only_startup = read_only_startup
    app.state.schema_ready = schema_ready
    if historical and not read_only_startup:
        historical_adapter = app.state.historical_adapter
        runtime.configure_historical(historical_adapter)

        async def close_historical_orders(at: datetime) -> None:
            def close() -> None:
                with SessionFactory() as session:
                    service = SimulationSessionService(session, clock=lambda: at)
                    current = service.active_for_source(HISTORICAL_SOURCE)
                    session.rollback()
                    opened = current.created_at if current else None
                    if opened is not None and opened.replace(tzinfo=opened.tzinfo or UTC) == historical_adapter.opens_at:
                        service.close_orders(current.simulation_session_id, at=at)
            await asyncio.to_thread(close)

        historical_adapter.on_complete = close_historical_orders
    if not historical:
        runtime.restore_market_state()
    if not read_only_startup and not historical:
        await runtime.recover_pending_orders(batch_size=512)
    if ssi_stream is not None:
        await ssi_stream.start(initial_symbols=runtime.active_ssi_symbols())
    settlement_scheduler = SettlementScheduler(SessionFactory)

    async def maintenance_cycle() -> None:
        async def market_cycle() -> None:
            try:
                await synchronize_market_display(app)
            except Exception:
                logging.getLogger(__name__).warning("SSI market display maintenance unavailable")

        async def settlement_cycle() -> None:
            if not read_only_startup:
                try:
                    await asyncio.to_thread(settlement_scheduler.run_once)
                except Exception:
                    logging.getLogger(__name__).exception("Settlement maintenance unavailable")

        await asyncio.gather(market_cycle(), settlement_cycle())

    maintenance_task = None if historical else asyncio.create_task(DataScheduler().run(
        maintenance_cycle, settings.settlement_poll_interval_seconds
    ))
    try:
        yield
    finally:
        if app.state.historical_adapter is not None:
            await app.state.historical_adapter.stop()
            if not read_only_startup:
                historical_adapter = app.state.historical_adapter
                with SessionFactory() as session:
                    service = SimulationSessionService(session, clock=historical_adapter.now)
                    current = service.active_for_source(HISTORICAL_SOURCE)
                    session.rollback()
                    if current and current.created_at.replace(
                        tzinfo=current.created_at.tzinfo or UTC,
                    ) == historical_adapter.opens_at:
                        service.save_historical_clock(current.simulation_session_id, historical_adapter.now())
        if maintenance_task is not None:
            maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance_task
        if ssi_stream is not None:
            await ssi_stream.stop()
        if ssi_adapter is not None:
            await ssi_adapter.aclose()


app = FastAPI(
    title="Trading Simulator",
    version="0.1.0",
    description="Simulated Vietnamese equity trading; no real orders are submitted.",
    lifespan=lifespan,
)
app.include_router(settings_router)
app.include_router(market_router)
app.include_router(portfolio_router)
app.include_router(analytics_router)
app.include_router(simulation_router)
app.include_router(trading_router)


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": "simulation"}
