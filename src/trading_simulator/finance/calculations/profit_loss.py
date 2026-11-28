def realized_profit_loss_vnd(
    *, gross_value_vnd: int, fee_vnd: int, tax_vnd: int, cost_basis_vnd: int
) -> int:
    """Calculate realized net P&L in O(1) using integer VND values."""
    if min(gross_value_vnd, fee_vnd, tax_vnd, cost_basis_vnd) < 0:
        raise ValueError("P&L inputs cannot be negative.")
    return gross_value_vnd - fee_vnd - tax_vnd - cost_basis_vnd
