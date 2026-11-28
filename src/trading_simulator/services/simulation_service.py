from dataclasses import dataclass

from trading_simulator.config.settings import Settings, get_settings


@dataclass(frozen=True, slots=True)
class SimulationStatus:
    enabled: bool
    market_data_source: str
    default_exchange: str


class SimulationService:
    """Application orchestration entry point; contains no financial calculations."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    def status(self) -> SimulationStatus:
        if not self._settings.simulation_mode:
            raise RuntimeError("Real-money trading is outside this simulator's supported scope")
        return SimulationStatus(
            enabled=True,
            market_data_source=self._settings.market_data_source,
            default_exchange=self._settings.default_exchange,
        )
