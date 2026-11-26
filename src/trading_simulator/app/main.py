import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from trading_simulator.api.ssi.client import RealSSIAdapter
from trading_simulator.api.ssi.websocket_client import SSIWebSocketClient
from trading_simulator.api.routes.analytics_routes import router as analytics_router
from trading_simulator.api.routes.conditional_order_routes import router as conditional_orders_router
from trading_simulator.api.routes.market_routes import router as market_router, synchronize_market_display
from trading_simulator.api.routes.portfolio_routes import router as portfolio_router
from trading_simulator.api.routes.risk_routes import router as risk_router
from trading_simulator.api.routes.simulation_routes import router as simulation_router
from trading_simulator.api.routes.trading_routes import router as trading_router
from trading_simulator.app.pages.settings import router as settings_router
from trading_simulator.config.logging_config import configure_logging
from trading_simulator.config.settings import get_settings
from trading_simulator.data.database.connection import SessionFactory
from trading_simulator.services.settlement_scheduler import SettlementScheduler
from trading_simulator.services.ssi_credential_service import SSICredentialService
from trading_simulator.services.shared_runtime import SharedRuntime
from trading_simulator.data.ingestion.data_scheduler import DataScheduler


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    read_only_startup = os.getenv("TRADING_SIMULATOR_READ_ONLY_STARTUP", "").strip().casefold() in {
        "1",
        "true",
        "yes",
    }
    configure_logging(settings.log_level, settings.log_file)
    runtime = SharedRuntime(SessionFactory)
    ssi_adapter = None
    ssi_stream = None
    if settings.market_data_source == "SSI":
        credentials = SSICredentialService(settings).resolve()
        ssi_stream = SSIWebSocketClient(settings, credentials, runtime)
        ssi_adapter = RealSSIAdapter(settings, authentication=ssi_stream)
    app.state.shared_runtime = runtime
    app.state.ssi_adapter = ssi_adapter
    app.state.ssi_stream = ssi_stream
    app.state.read_only_startup = read_only_startup
    runtime.restore_market_state()
    if not read_only_startup:
        await runtime.recover_pending_orders(batch_size=512)
    if ssi_stream is not None:
        await ssi_stream.start(initial_symbols=runtime.active_ssi_symbols())
    async def maintenance_cycle() -> None:
        async def market_cycle() -> None:
            try:
                await synchronize_market_display(app)
            except Exception:
                import logging
                logging.getLogger(__name__).warning("SSI market display maintenance unavailable")

        async def settlement_cycle() -> None:
            if not read_only_startup:
                try:
                    await asyncio.to_thread(SettlementScheduler(SessionFactory).run_once)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Settlement maintenance unavailable")

        await asyncio.gather(market_cycle(), settlement_cycle())

    maintenance_task = asyncio.create_task(DataScheduler().run(
        maintenance_cycle, settings.settlement_poll_interval_seconds
    ))
    try:
        yield
    finally:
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
app.include_router(risk_router)
app.include_router(analytics_router)
app.include_router(conditional_orders_router)
app.include_router(simulation_router)
app.include_router(trading_router)


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": "simulation"}
