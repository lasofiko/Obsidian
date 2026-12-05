from typing import Literal, Optional
from datetime import date

from pydantic import BaseModel, Field, HttpUrl
from shared.contracts import EvidenceItem


class Source(BaseModel):
    name: str
    url: HttpUrl


class Trigger(BaseModel):
    type: Literal["product", "risk"]
    product: Optional[str] = None
    rule_id: str
    reason: str
    product_id: str | None = None
    situation: str | None = None
    category: str | None = None
    categories: list[str] = Field(default_factory=list)
    priority: Literal["high", "medium", "low"] = "medium"
    matched_rule_ids: list[str] = Field(default_factory=list)
    situations: list[str] = Field(default_factory=list)
    additional: list["Recommendation"] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    credit: bool = False
    risk_hold: bool = False
    blocked: bool = False


class Recommendation(BaseModel):
    product_id: str
    product: str
    reason: str
    checks: list[str] = Field(default_factory=list)
    credit: bool = False
    blocked: bool = False


class Event(BaseModel):
    event_id: str
    inn: str = Field(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")
    company_name: str
    event_type: str
    description: str
    verification_status: Literal["verified"]
    sources: list[Source] = Field(min_length=1)
    triggers: list[Trigger] = Field(min_length=1)
    confidence: str | None = None
    identification: str | None = None
    risk_review: list[str] = Field(default_factory=list)
    attributes: dict = Field(default_factory=dict)


class SelectionEvent(Event):
    region: str | None = None
    category: str | None = None
    okved: str | None = None
    event_date: date | None = None
    evidence: list[EvidenceItem] = Field(default_factory=list)
