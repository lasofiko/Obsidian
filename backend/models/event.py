from typing import Literal, Optional

from pydantic import BaseModel, Field, HttpUrl


class Source(BaseModel):
    name: str
    url: HttpUrl


class Trigger(BaseModel):
    type: Literal["product", "risk"]
    product: Optional[str] = None
    rule_id: str
    reason: str


class Event(BaseModel):
    event_id: str
    inn: str = Field(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")
    company_name: str
    event_type: str
    description: str
    verification_status: Literal["verified"]
    sources: list[Source] = Field(min_length=1)
    triggers: list[Trigger] = Field(min_length=1)
