from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NAVComponents:
    cash_vnd: int
    securities_vnd: int
    receivables_vnd: int = 0
    payables_vnd: int = 0
    liabilities_vnd: int = 0

    def __post_init__(self) -> None:
        if any(value < 0 for value in (
            self.cash_vnd, self.securities_vnd, self.receivables_vnd,
            self.payables_vnd, self.liabilities_vnd,
        )):
            raise ValueError("NAV components must be non-negative VND amounts.")

    @property
    def nav_vnd(self) -> int:
        """Compute NAV in O(1), using integer VND and one canonical formula."""
        return self.cash_vnd + self.securities_vnd + self.receivables_vnd - self.payables_vnd - self.liabilities_vnd
