"""Общие контракты передачи данных. ИНН передаётся строкой."""
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, JsonValue, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Inn = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]


class RawRecord(BaseModel):
    source: Text
    source_url: HttpUrl
    source_record_id: Text
    title: Text | None = None
    text: Text
    published_at: AwareDatetime | None = None
    collected_at: AwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    inn: Inn | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class Company(BaseModel):
    inn: Inn
    ogrn: Text | None = None
    ogrnip: Text | None = None
    name: Text
    normalized_name: Text | None = None
    region: Text | None = None
    main_okved: Text | None = None
    additional_okveds: list[Text] = Field(default_factory=list)
    category: Text | None = None
    as_of: date


class Evidence(BaseModel):
    source_url: HttpUrl
    quote: Text


class EventCandidate(BaseModel):
    raw_record_id: int = Field(gt=0)
    event_key: Text | None = None
    revision: int = Field(default=1, ge=1)
    event_type: Text | None = None
    company_name: Text | None = None
    inn: Inn | None = None
    event_date: date | None = None
    description: Text | None = None
    identification: Literal["matched", "ambiguous", "unknown", "sector"]
    verification: Literal["verified", "unverified", "conflicting", "cancelled"]
    reason: Text
    evidence: list[Evidence] = Field(default_factory=list)
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


class Trigger(BaseModel):
    event_id: Text
    inn: Inn
    type: Literal["sale", "risk"]
    product_or_risk: Text
    rule_id: Text
    reason: Text
    formed_at: AwareDatetime
