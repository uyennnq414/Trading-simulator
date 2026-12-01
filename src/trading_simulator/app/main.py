import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from trading_simulator.api.routes.analytics_routes import router as analytics_router
from trading_simulator.api.routes.market_routes import router as market_router, synchronize_market_display
from trading_simulator.api.routes.portfolio_routes import router as portfolio_router
from trading_simulator.api.routes.simulation_routes import router as simulation_router
from trading_simulator.api.routes.trading_routes import router as trading_router
from trading_simulator.api.routes.settings_routes import router as settings_router
from trading_simulator.config.logging_config import configure_logging
from trading_simulator.config.settings import ConfigError, get_settings
from trading_simulator.data.database.connection import (
    SessionFactory, mark_read_only_request, reset_read_only_request,
)
from trading_simulator.services.settlement_scheduler import SettlementScheduler
from trading_simulator.services.simulation_session_service import SimulationSessionService
from trading_simulator.services.shared_runtime import SharedRuntime
from trading_simulator.data.ingestion.data_scheduler import DataScheduler
from trading_simulator.data.ingestion.business_config_seed import register_historical_day
from trading_simulator.data.ingestion.historical_data_loader import (
    BUSINESS_ZONE, HISTORICAL_SOURCE, HistoricalDataLoader, SQLiteMarketDataAdapter,
)


def _close_orders_at_end(adapter: SQLiteMarketDataAdapter):
    """End of the trading day (15:00): open orders of the day's simulation expire."""
    async def close_historical_orders(at: datetime) -> None:
        def close() -> None:
            with SessionFactory() as session:
                service = SimulationSessionService(session, clock=lambda: at)
                current = service.active_for_source(HISTORICAL_SOURCE)
                session.rollback()
                opened = current.created_at if current else None
                if opened is not None and opened.replace(tzinfo=opened.tzinfo or UTC) == adapter.opens_at:
                    service.close_orders(current.simulation_session_id, at=at)
        await asyncio.to_thread(close)
    return close_historical_orders


def _save_clock(adapter: SQLiteMarketDataAdapter) -> None:
    with SessionFactory() as session:
        service = SimulationSessionService(session, clock=adapter.now)
        current = service.active_for_source(HISTORICAL_SOURCE)
        session.rollback()
        if current and current.created_at.replace(tzinfo=current.created_at.tzinfo or UTC) == adapter.opens_at:
            service.save_historical_clock(current.simulation_session_id, adapter.now())


_SWITCH_LOCK = asyncio.Lock()


async def switch_historical_session(app: FastAPI, as_of: datetime) -> None:
    """Open a new simulation (other day or start session) inside the running API, without restarting the process.

    Same steps as a start with --confirm-switch: archive the current simulation (pending orders cancelled, history
    and obligations kept), open a fresh 1 tỷ VND session, register the day's equities, then replace the clock and the
    matching runtime. Requests read app.state on every call, so they move to the new day at once."""
    if app.state.historical_adapter is None or not getattr(app.state, "historical_switch_allowed", False):
        raise RuntimeError("HISTORICAL_SWITCH_UNAVAILABLE")
    async with _SWITCH_LOCK:
        old = app.state.historical_adapter
        market_files = old.loader
        new = SQLiteMarketDataAdapter(market_files, as_of)  # rejects a day outside the archive before any change
        await old.stop()
        old.state = "PAUSED" if old.state != "COMPLETED" else old.state  # no order admission on the old clock
        await asyncio.to_thread(_save_clock, old)

        def open_session() -> None:
            with SessionFactory() as session:
                service = SimulationSessionService(session, clock=new.now)
                previous = service.active_for_source(HISTORICAL_SOURCE)
                if previous is None:
                    try:
                        previous = service.single_active()
                    except ConfigError:
                        previous = None
                session.rollback()
                service.reset(
                    previous.owner_id if previous else uuid4(),
                    idempotency_key=f"demo-switch:{uuid4().hex}", profile_id=HISTORICAL_SOURCE,
                )
            try:
                register_historical_day(SessionFactory, new.trading_date, market_files)
            except (SQLAlchemyError, ValueError):
                logging.getLogger(__name__).warning("HISTORICAL_SECURITY_REGISTRATION_UNAVAILABLE")

        await asyncio.to_thread(open_session)
        runtime = SharedRuntime(SessionFactory, read_only=False, vn30=market_files.constituents)
        runtime.configure_historical(new)
        try:
            await runtime.finalize_pending_mtl(HISTORICAL_SOURCE)
        except Exception:
            logging.getLogger(__name__).exception("MTL restart recovery unavailable")
        new.on_complete = _close_orders_at_end(new)
        app.state.historical_adapter = new
        app.state.shared_runtime = runtime
        app.state.read_only_startup = False  # a simulation of this day is open now: business writes allowed
        new.start_at_session()


def _active_session_open(loader: HistoricalDataLoader) -> datetime | None:
    """Opening time of the active historical simulation, when its day is still in the archive."""
    try:
        with SessionFactory() as session:
            active = SimulationSessionService(session).active_for_source(HISTORICAL_SOURCE)
            session.rollback()
    except (ConfigError, SQLAlchemyError, ValueError):
        return None
    if active is None:
        return None
    opened = active.created_at.replace(tzinfo=active.created_at.tzinfo or UTC)
    return opened if opened.astimezone(BUSINESS_ZONE).date() in loader.available_days() else None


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
    if not historical:
        # Historical Replay is the only trading mode. SSI/NEO are used only by the offline collector
        # (collect.py); the backend opens no realtime connection and accepts no business writes here.
        read_only_startup = True
        logging.getLogger(__name__).warning("REALTIME_TRADING_DISABLED: set MARKET_DATA_SOURCE=SQLITE_HISTORICAL")
    app.state.historical_adapter = None
    if historical:
        # No day given (plain start.bat): reopen the day of the simulation in use, so a restart resumes it instead of
        # landing read-only on the newest day.
        as_of = datetime.fromisoformat(settings.historical_as_of) if settings.historical_as_of else _active_session_open(market_files)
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
    # Read-only only because no simulation is open for this day yet (fresh install, other day last time):
    # "Đổi ngày mô phỏng" may still open one in-process. Every other read-only reason keeps blocking writes.
    switch_allowed = historical and not read_only_startup
    if historical and not read_only_startup and not switch_key:
        adapter = app.state.historical_adapter
        with SessionFactory() as session:
            try:
                service = SimulationSessionService(session, clock=adapter.now)
                active = service.active_for_source(HISTORICAL_SOURCE)
                if active is None:
                    # First run (no simulation at all): open one directly, nothing is archived.
                    switch_key = f"first-run:{uuid4().hex}"
                    logging.getLogger(__name__).info("No historical simulation yet: opening the first one.")
                elif active.created_at.replace(tzinfo=active.created_at.tzinfo or UTC) != adapter.opens_at:
                    read_only_startup = True
                else:
                    checkpoint = service.historical_checkpoint(active.simulation_session_id)
                    if checkpoint is not None:
                        adapter.restore_checkpoint(checkpoint)
            except (ConfigError, SQLAlchemyError, ValueError):
                read_only_startup = True
                switch_allowed = False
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
    if historical and not read_only_startup:
        # New published days need their VN30 equities in Security (insert-only, idempotent).
        try:
            registered = register_historical_day(SessionFactory, app.state.historical_adapter.trading_date, market_files)
            if registered["securities_inserted"]:
                logging.getLogger(__name__).info("Historical securities registered: %s", registered)
        except (SQLAlchemyError, ValueError):
            logging.getLogger(__name__).warning("HISTORICAL_SECURITY_REGISTRATION_UNAVAILABLE")
    runtime = SharedRuntime(SessionFactory, read_only=read_only_startup, vn30=market_files.constituents)
    ssi_adapter = None  # realtime SSI disabled (Historical Replay only)
    ssi_stream = None
    app.state.shared_runtime = runtime
    app.state.ssi_adapter = ssi_adapter
    app.state.ssi_stream = ssi_stream
    app.state.read_only_startup = read_only_startup
    app.state.historical_switch_allowed = switch_allowed
    app.state.schema_ready = schema_ready
    if historical and not read_only_startup:
        historical_adapter = app.state.historical_adapter
        runtime.configure_historical(historical_adapter)
        # Restart recovery: an accepted MTL that was not yet finalized becomes LO or is cancelled before playback.
        try:
            await runtime.finalize_pending_mtl(HISTORICAL_SOURCE)
        except Exception:
            logging.getLogger(__name__).exception("MTL restart recovery unavailable")

        historical_adapter.on_complete = _close_orders_at_end(historical_adapter)
        if switch_key:
            # A new session opened at 09:15 or 13:00 starts there directly (no order exists before it).
            historical_adapter.start_at_session()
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
                _save_clock(app.state.historical_adapter)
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


class _ReadOnlyRequests:
    """GET/HEAD requests read a consistent SQLite WAL snapshot without the write lock (see connection.py)."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        token = mark_read_only_request(scope.get("method") in {"GET", "HEAD"})
        try:
            await self.inner(scope, receive, send)
        finally:
            reset_read_only_request(token)


app.add_middleware(_ReadOnlyRequests)
app.include_router(settings_router)
app.include_router(market_router)
app.include_router(portfolio_router)
app.include_router(analytics_router)
app.include_router(simulation_router)
app.include_router(trading_router)


# ---------------------------------------------------------------- error logging
# Mọi phản hồi lỗi đều được ghi vào LOG_FILE (mặc định logs/trading_simulator.log) kèm mã HTTP, phương thức, đường
# dẫn và mã lý do nghiệp vụ, đủ để truy nguyên. Không ghi thân yêu cầu, tham số truy vấn hay giá trị nhập (có thể
# chứa khóa API ở trang cấu hình SSI).
_api_log = logging.getLogger("trading_simulator.api")


def _reason(detail: object) -> str:
    if isinstance(detail, dict):
        return str(detail.get("reason") or detail.get("status") or detail.get("message") or "")[:200]
    return str(detail or "")[:200]


@app.exception_handler(StarletteHTTPException)
async def _log_http_error(request: Request, exc: StarletteHTTPException):
    level = logging.ERROR if exc.status_code >= 500 else logging.INFO
    _api_log.log(level, "HTTP %s %s %s reason=%s", exc.status_code, request.method, request.url.path, _reason(exc.detail))
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _log_validation_error(request: Request, exc: RequestValidationError):
    fields = ", ".join(".".join(str(part) for part in error.get("loc", ())) + f":{error.get('type')}"
                       for error in exc.errors()[:5])
    _api_log.info("HTTP 422 %s %s invalid=%s", request.method, request.url.path, fields)
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _log_unhandled_error(request: Request, exc: Exception):
    _api_log.exception("HTTP 500 %s %s unhandled %s", request.method, request.url.path, type(exc).__name__)
    return JSONResponse(status_code=500, content={"detail": {
        "reason": "INTERNAL_ERROR", "message": "Lỗi máy chủ; xem logs/trading_simulator.log để biết nguyên nhân.",
    }})


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": "simulation"}
