import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from trading_simulator.config.settings import ConfigError
from trading_simulator.data.database.models import ExchangeRuleConfig

SIMULATED_RULE_POLICY = "SIMULATED_RULE_POLICY"
_POLICY_PREFIX = f"{SIMULATED_RULE_POLICY}:"


@dataclass(frozen=True, slots=True)
class ExchangeRule:
    exchange: str
    security_type: str
    rule_type: str
    rule_value: dict[str, Any]
    config_version: str
    effective_from: date
    effective_to: date | None
    source_reference: str | None


CONFIG_RULE_EXCHANGE = "HOSE"
# Session codes of config/luat_hose.json -> simulator session states, and its order codes -> OrderType values.
_CONFIG_SESSIONS = {"ATO": "ATO", "LT_SANG": "CONTINUOUS", "LT_CHIEU": "CONTINUOUS", "ATC": "ATC"}
_CONFIG_ORDER_TYPES = {"LO": "LIMIT", "ATO": "ATO", "ATC": "ATC", "MTL": "MTL"}


@lru_cache(maxsize=1)
def config_hose_rules() -> tuple[ExchangeRule, ...]:
    """HOSE equity rules from the shared OrderTempo configuration (cau_hinh.luat(), config/luat_hose.json).

    The only HOSE rule source; effective from ``hieu_luc_tu`` without an end date. Loaded once per process.
    """
    from trading_simulator.data.collector import cau_hinh as CH

    try:
        raw = CH.luat()
        start = CH.hieu_luc_luat()
        version = f"OT-HOSE-{CH.ma_bam_lich()}"
        lower, bands = 0, []
        for step in raw["buoc_gia"]:
            upper = step["duoi"]
            bands.append({"lower": lower, "upper": upper, "tick": int(step["buoc"])})
            lower = upper
        lot = int(raw["lo"])
        rate = str(Decimal(str(raw["bien_do_pct"])) / 100)
        auction_share = str(Decimal(str(raw.get("thanh_khoan_dinh_ky_pct", 20))) / 100)
        statuses = raw["trang_thai_ma"]
        allowed, blocked = list(statuses["cho_phep"]), list(statuses["chan"])
        windows = []
        for phase in raw["phien"]:
            state = _CONFIG_SESSIONS.get(phase["ma"])
            if state is None:
                continue
            continuous = state == "CONTINUOUS"
            order_types = [_CONFIG_ORDER_TYPES[code] for code in phase.get("lenh", []) if code in _CONFIG_ORDER_TYPES]
            changeable = bool(phase.get("huy", False))
            windows.append({
                "state": state, "start": phase["tu"], "end": phase["den"],
                "allowed_order_types": order_types,
                # Continuous windows match on observed depth/trades. ATO/ATC accept orders that execute once at
                # the end of the window (historical auction matching); OrderTempo forbids amend/cancel there.
                "allowed_actions": {
                    "PLACE": bool(order_types), "AMEND": changeable, "CANCEL": changeable, "MATCH": continuous,
                },
            })
        source = "ORDERTEMPO_CONFIG: luat_hose.json; " + "; ".join(raw.get("nguon", []))
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ConfigError(f"Shared HOSE rule configuration unreadable ({type(exc).__name__}).") from exc
    values = {
        "BAND": {"rates_by_status": {status: rate for status in allowed}},
        "TICK": {"bands": bands},
        "LOT": {"lot_size": lot, "odd_lot_min": 1, "odd_lot_max": lot - 1, "allow_odd_lot": False},
        "STATUS": {"allowed_statuses": allowed, "blocked_statuses": blocked},
        "SESSION": {"timezone": "Asia/Ho_Chi_Minh", "windows": windows, "auction_liquidity_share": auction_share},
    }
    return tuple(
        ExchangeRule(
            exchange=CONFIG_RULE_EXCHANGE, security_type="EQUITY", rule_type=rule_type, rule_value=value,
            config_version=version, effective_from=start, effective_to=None, source_reference=source[:512],
        )
        for rule_type, value in values.items()
    )


class ExchangeRuleEngine:
    def __init__(self, session: Session, *, historical_demo: bool = False) -> None:
        self._session = session
        self.historical_demo = historical_demo

    @property
    def database_session(self) -> Session:
        return self._session

    def active_rules(
        self, exchange: str, security_type: str, *, on_date: date
    ) -> dict[str, ExchangeRule]:
        if exchange.upper() == CONFIG_RULE_EXCHANGE:
            # One HOSE source shared with the collector and the trading/settlement calendar. Database HOSE
            # rule versions (demo, VN-EQUITY-6.3) are kept for audit but not consulted.
            if security_type.upper() != "EQUITY":
                return {}
            return {rule.rule_type: rule for rule in config_hose_rules() if rule.effective_from <= on_date}
        statement = select(ExchangeRuleConfig).where(
            ExchangeRuleConfig.exchange == exchange.upper(),
            ExchangeRuleConfig.security_type == security_type.upper(),
            ExchangeRuleConfig.effective_from <= on_date,
            (ExchangeRuleConfig.effective_to.is_(None))
            | (ExchangeRuleConfig.effective_to >= on_date),
        )
        policy_row = func.coalesce(ExchangeRuleConfig.source_reference, "").startswith(
            _POLICY_PREFIX, autoescape=True,
        )
        if not self.historical_demo:
            statement = statement.where(~policy_row)
        observed: dict[str, ExchangeRule] = {}
        simulated: dict[str, ExchangeRule] = {}
        for row in self._session.scalars(statement):
            result = simulated if (row.source_reference or "").startswith(_POLICY_PREFIX) else observed
            if row.rule_type in result:
                raise ConfigError(
                    f"Multiple effective {row.rule_type} rule versions for "
                    f"{exchange}/{security_type} on {on_date}."
                )
            result[row.rule_type] = ExchangeRule(
                exchange=row.exchange,
                security_type=row.security_type,
                rule_type=row.rule_type,
                rule_value=row.rule_value,
                config_version=row.config_version,
                effective_from=row.effective_from,
                effective_to=row.effective_to,
                source_reference=row.source_reference,
            )
        return {**simulated, **observed}

    def require_rule(
        self, exchange: str, security_type: str, rule_type: str, *, on_date: date
    ) -> ExchangeRule:
        rule = self.active_rules(exchange, security_type, on_date=on_date).get(
            rule_type.upper()
        )
        if rule is None:
            raise ConfigError(
                f"No effective {rule_type.upper()} rule for "
                f"{exchange}/{security_type} on {on_date}."
            )
        return rule

    def import_json_file(self, path: str | Path) -> int:
        """Publish a versioned equity ruleset atomically; repeat imports are safe."""
        bundle = json.loads(Path(path).read_text(encoding="utf-8"))
        version = bundle["version"].strip()
        start = date.fromisoformat(bundle["effective_from"])
        raw_end = bundle.get("effective_to")
        end = date.fromisoformat(raw_end) if raw_end else None
        markets = bundle["markets"]
        if not 1 <= len(version) <= 32 or (end is not None and end < start):
            raise ValueError("Invalid exchange ruleset version or effective dates.")
        if not isinstance(markets, dict) or not markets or markets.keys() - {"HOSE", "HNX", "UPCOM"}:
            raise ValueError("Exchange rules require HOSE, HNX or UPCOM market codes.")
        sources = {exchange: market["source_reference"].strip() for exchange, market in markets.items()}
        bases = {source.startswith(_POLICY_PREFIX) for source in sources.values()}
        if len(bases) != 1:
            raise ValueError("A rule bundle must use one policy basis.")
        simulated_bundle = bases.pop()
        policy_row = func.coalesce(ExchangeRuleConfig.source_reference, "").startswith(
            _POLICY_PREFIX, autoescape=True,
        )
        if self._session.in_transaction():
            raise ConfigError("Importing exchange rules requires a clean session.")
        imported = 0
        with self._session.begin():
            existing = self._session.scalars(select(ExchangeRuleConfig).where(
                ExchangeRuleConfig.exchange.in_(markets),
                (ExchangeRuleConfig.config_version == version)
                | (
                    (ExchangeRuleConfig.security_type == "EQUITY")
                    & (policy_row if simulated_bundle else ~policy_row)
                    & (
                        ExchangeRuleConfig.effective_to.is_(None)
                        | (ExchangeRuleConfig.effective_to >= start)
                    )
                    & (
                        ExchangeRuleConfig.effective_from <= end
                        if end is not None else True
                    )
                ),
            ))
            by_rule: dict[tuple[str, str], list[ExchangeRuleConfig]] = {}
            for row in existing:
                by_rule.setdefault((row.exchange, row.rule_type), []).append(row)
            for exchange, market in markets.items():
                source = sources[exchange]
                rules = market["rules"]
                if not source or rules.keys() != {"BAND", "TICK", "LOT", "STATUS", "SESSION"}:
                    raise ValueError(f"Incomplete equity ruleset for {exchange}.")
                for rule_type, value in rules.items():
                    if not isinstance(value, dict):
                        raise ValueError(f"Invalid rule value for {exchange}/{rule_type}.")
                    rows = by_rule.get((exchange, rule_type), [])
                    if rows:
                        if len(rows) == 1:
                            row = rows[0]
                            if (
                                row.security_type == "EQUITY"
                                and row.config_version == version
                                and row.effective_from == start and row.effective_to == end
                                and row.source_reference == source and row.rule_value == value
                            ):
                                continue
                        raise ConfigError(f"Conflicting version of {exchange}/{rule_type}.")
                    self._session.add(ExchangeRuleConfig(
                        exchange=exchange,
                        security_type="EQUITY",
                        rule_type=rule_type,
                        rule_value=value,
                        config_version=version,
                        effective_from=start,
                        effective_to=end,
                        source_reference=source,
                    ))
                    imported += 1
        return imported
