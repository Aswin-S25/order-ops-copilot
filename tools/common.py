from pydantic import BaseModel

from tools.registry import ToolError


class Amount(BaseModel):
    amount_minor: int
    currency: str
    display: str

    @classmethod
    def of(cls, amount_minor: int, currency: str) -> "Amount":
        units, minor = divmod(amount_minor, 100)
        return cls(
            amount_minor=amount_minor,
            currency=currency,
            display=f"{currency} {units:,}.{minor:02d}",
        )


def order_not_found() -> ToolError:
    return ToolError("NOT_FOUND", "No order with that id or number was found for this user.")
