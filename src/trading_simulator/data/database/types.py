from decimal import Decimal

from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator


class ExactDecimal(TypeDecorator[Decimal]):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect) -> str | None:
        if value is None:
            return None
        decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
        if not decimal_value.is_finite():
            raise ValueError("Database decimals must be finite.")
        return format(decimal_value, "f")

    def process_result_value(self, value: str | None, dialect) -> Decimal | None:
        return Decimal(value) if value is not None else None
