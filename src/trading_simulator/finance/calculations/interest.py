from trading_simulator.finance.policies.policy_manager import SimulationPolicy


def margin_interest_vnd(debt_vnd: int, days: int, policy: SimulationPolicy) -> int:
    """Calculate policy-rate interest in O(1); day count comes from versioned policy."""
    if debt_vnd < 0 or days < 0:
        raise ValueError("Debt and days cannot be negative.")
    if policy.margin_interest_day_count <= 0:
        raise ValueError("Policy interest day count must be positive.")
    return policy.round_vnd(
        debt_vnd * policy.margin_interest_rate * days / policy.margin_interest_day_count
    )
