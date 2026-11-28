import json
from dataclasses import dataclass
from datetime import date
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
