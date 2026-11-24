from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from trading_simulator.app.pages.settings import router as settings_router
from trading_simulator.config.logging_config import configure_logging
from trading_simulator.config.settings import get_settings
from trading_simulator.data.database.connection import SessionFactory
from trading_simulator.services.ssi_credential_service import SSICredentialService


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_file)
    if settings.market_data_source == "SSI":
        with SessionFactory() as session:
            SSICredentialService(session, settings).resolve()
    yield


app = FastAPI(
    title="Trading Simulator",
    version="0.1.0",
    description="Simulated Vietnamese equity trading; no real orders are submitted.",
    lifespan=lifespan,
)
app.include_router(settings_router)


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": "simulation"}
