"""Общие контракты передачи данных. ИНН передаётся строкой."""
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, JsonValue, StringConstraints, field_validator, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Inn = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]
EvidenceKind = Literal["decision", "identity", "scope", "date", "cancellation"]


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
    full_name: Text | None = None
    short_name: Text | None = None
    normalized_name: Text | None = None
    region: Text | None = None
    main_okved: Text | None = None
    additional_okveds: list[Text] = Field(default_factory=list)
    category: Text | None = None
    as_of: date

    @field_validator("full_name", "short_name", mode="before")
    @classmethod
    def normalize_optional_name(cls, value):
        # Older registry snapshots may contain empty strings instead of null.
        return value.strip() or None if isinstance(value, str) else value


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: HttpUrl
    quote: Text

    def matches(self, source_url: HttpUrl, text: str) -> bool:
        return self.source_url == source_url and self.quote in text


class LocatedEvidence(Evidence):
    kind: EvidenceKind
    start: int = Field(ge=0)
    end: int = Field(gt=0)

    @model_validator(mode="after")
    def check_span(self):
        if self.end - self.start != len(self.quote):
            raise ValueError("Границы фрагмента должны соответствовать длине цитаты")
        return self

    @classmethod
    def from_text(cls, kind: EvidenceKind, quote: str, source_url: HttpUrl, text: str, *, start: int | None = None):
        quote = quote.strip()
        if start is None:
            start = text.index(quote)
        end = start + len(quote)
        if text[start:end] != quote:
            raise ValueError("Цитата отсутствует в указанной позиции")
        return cls(kind=kind, quote=quote, source_url=source_url, start=start, end=end)

    def matches(self, source_url: HttpUrl, text: str) -> bool:
        return self.source_url == source_url and text[self.start:self.end] == self.quote


EvidenceItem = LocatedEvidence | Evidence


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
    evidence: list[EvidenceItem] = Field(default_factory=list)
    attributes: dict[str, JsonValue] = Field(default_factory=dict)


class Trigger(BaseModel):
    event_id: Text
    inn: Inn
    type: Literal["sale", "risk"]
    product_or_risk: Text
    rule_id: Text
    reason: Text
    formed_at: AwareDatetime
    situation: Text | None = None
    category: Text | None = None
    priority: Literal["high", "medium", "low"] = "medium"
    matched_rule_ids: list[str] = Field(default_factory=list)
    additional: list[dict[str, JsonValue]] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)
    blocked: bool = False
