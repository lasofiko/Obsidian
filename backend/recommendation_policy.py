"""Configuration for ranking verified signals and presenting expert priorities."""
from datetime import date
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from backend.rules import Catalog

CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"
FACTORS = ("product", "significance", "recency", "evidence", "preference", "potential", "independence")


class FeaturedTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trigger_id: str
    enabled: bool = True
    rank: int = Field(ge=1)
    priority_boost: int = Field(ge=0, le=20)
    reason: str = Field(min_length=1)
    relevance_type: Literal["expert_priority", "product_campaign", "seasonality", "strategy"]
    product_ids: list[str] = Field(default_factory=list)
    starts_on: date | None = None
    ends_on: date | None = None
    source_url: HttpUrl | None = None

    @model_validator(mode="after")
    def check_period(self):
        if self.starts_on and self.ends_on and self.starts_on > self.ends_on:
            raise ValueError("Недопустимый период актуальности")
        if self.relevance_type == "product_campaign" and not (self.starts_on and self.ends_on and self.source_url):
            raise ValueError("Кампании необходимы подтверждённый источник и сроки")
        return self


class RecommendationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weights: dict[str, int]
    default_days: int = Field(gt=0)
    event_days: dict[str, int]
    rule_days: dict[str, int]
    urgency_days: int = Field(gt=0)
    max_featured_bonus: int = Field(ge=0, le=20)
    feedback: dict[str, int]
    featured_triggers: list[FeaturedTrigger]

    @model_validator(mode="after")
    def check_weights(self):
        if set(self.weights) != set(FACTORS) or sum(self.weights.values()) != 100 or min(self.weights.values()) <= 0:
            raise ValueError("Сумма положительных весов семи факторов должна составлять 100")
        if any(days < 1 for days in (*self.event_days.values(), *self.rule_days.values())):
            raise ValueError("Срок актуальности должен быть положительным")
        if len({item.trigger_id for item in self.featured_triggers}) != len(self.featured_triggers):
            raise ValueError("Актуальные триггеры должны быть уникальны")
        if len({item.rank for item in self.featured_triggers}) != len(self.featured_triggers):
            raise ValueError("Позиции актуальных триггеров должны быть уникальны")
        return self

    def active(self, today):
        return sorted(
            (item for item in self.featured_triggers if item.enabled
             and (item.starts_on is None or item.starts_on <= today)
             and (item.ends_on is None or today <= item.ends_on)),
            key=lambda item: item.rank,
        )


@lru_cache(maxsize=2)
def _load(policy_source, catalog_source):
    policy = RecommendationPolicy.model_validate(yaml.safe_load(policy_source))
    catalog = Catalog.model_validate(yaml.safe_load(catalog_source))
    rules = {rule.id: rule for rule in catalog.rules}
    if set(policy.rule_days) - rules.keys():
        raise ValueError("Настроен срок для неизвестного правила")
    for item in policy.featured_triggers:
        if item.trigger_id not in rules or rules[item.trigger_id].type != "product":
            raise ValueError(f"{item.trigger_id}: требуется существующее продуктовое правило")
        if set(item.product_ids) - catalog.products.keys():
            raise ValueError(f"{item.trigger_id}: указан неизвестный продукт")
    version = sha256(policy_source + b"\0" + catalog_source).hexdigest()
    return policy, rules, version


def load_recommendation_policy():
    return _load((CONFIG_DIR / "recommendations.yaml").read_bytes(),
                 (CONFIG_DIR / "triggers.yaml").read_bytes())
