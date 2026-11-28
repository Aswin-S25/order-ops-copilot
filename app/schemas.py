from pydantic import BaseModel


class Money(BaseModel):
    amount_minor: int
    currency: str
