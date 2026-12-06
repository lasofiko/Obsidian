"""Public input contracts for recommendations and manager actions."""
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

Choice = Annotated[str, Field(min_length=1, max_length=160)]
Choices = Annotated[list[Choice], Field(max_length=100)]
EventId = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
FeedbackReason = Literal["industry", "product", "outdated", "unreliable", "already_working", "insufficient", "other"]


class ManagerPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regions: Choices = Field(default_factory=list)
    industries: Choices = Field(default_factory=list)
    categories: Choices = Field(default_factory=list)
    event_types: Choices = Field(default_factory=list)
    products: Choices = Field(default_factory=list)
    min_score: int = Field(default=0, ge=0, le=100)
    show_risk: bool = True


class RecommendationFilters(BaseModel):
    view: Literal["recommended", "urgent", "new", "complex", "favorite", "working", "review", "risk"] = "recommended"
    sort: Literal["relevance", "date", "confidence", "amount"] = "relevance"
    search: str | None = Field(default=None, max_length=200)
    region: Choice | None = None
    industry: Choice | None = None
    category: Choice | None = None
    event_type: Choice | None = None
    trigger_id: Choice | None = None
    product: Choice | None = None
    source: Choice | None = None
    featured_only: bool = False
    date_from: date | None = None
    date_to: date | None = None
    min_score: int | None = Field(default=None, ge=0, le=100)
    min_confidence: int | None = Field(default=None, ge=0, le=100)
    min_amount: FiniteFloat | None = Field(default=None, ge=0, lt=10**18)
    max_amount: FiniteFloat | None = Field(default=None, ge=0, lt=10**18)
    has_risk: bool | None = None
    identification: Literal["matched", "unconfirmed"] | None = None
    work_status: Literal["working", "available"] | None = None
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=250)

    @model_validator(mode="after")
    def check_ranges(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("Начало периода позже окончания")
        if self.min_amount is not None and self.max_amount is not None and self.min_amount > self.max_amount:
            raise ValueError("Минимальная сумма выше максимальной")
        return self


class Interaction(BaseModel):
    action: Literal["opened", "source", "favorite", "working", "relevant", "irrelevant", "hidden"]
    active: bool = True
    reason: FeedbackReason | None = None


class Impressions(BaseModel):
    ids: list[EventId] = Field(max_length=50)


class PriorityFactor(BaseModel):
    value: float | None
    weight: int
    effective_weight: float | None
    basis: str


class FeedItem(BaseModel):
    id: EventId
    company_id: str
    company_name: str
    region: str | None
    category: str | None
    okved: str | None
    matched: bool
    favorite: bool
    working: bool
    relevant: bool
    irrelevant: bool
    has_risk: bool
    hold: bool
    eligible: bool | None
    event_date: date | None
    valid_until: date | None
    detected_at: datetime
    formed_at: datetime
    deadline: date | None
    amount: float | None
    confidence: int | None
    score: float | None
    base_score: float | None
    factors: dict[str, PriorityFactor] | None
    independent: int
    featured_rule: str | None
    featured_bonus: int | None
    summary: dict
    active_rules: list[str]
    active_products: list[str]


class FeedPage(BaseModel):
    items: list[FeedItem]
    total: int
    next_cursor: str | None
    as_of: date
    updating: bool
    personalized: bool
    previous_login_at: datetime | None


class RecommendationDetail(BaseModel):
    id: EventId
    inn: str
    company: dict | None
    events: list[dict]
    has_risk: bool
    hold: bool
    next_offset: int | None
