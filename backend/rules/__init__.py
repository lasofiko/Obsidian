from pathlib import Path
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.models.contracts import Candidate, Text
from backend.models.event import Recommendation, Trigger
from ml.entity_resolver import normalize_text


Category = Literal["procurement", "business", "production", "commerce", "finance", "foreign_trade", "risk", "support", "employment"]
Support = Literal["existing", "evidence", "normalized_input", "data_required"]
Priority = Literal["high", "medium", "low"]
PROCUREMENT_CONTRACT = "procurement_contract_terms"
STRUCTURED_TYPES = {"procurement_activity", "company_registration", "financial_statement", "bankruptcy_filing",
                    "supplier_registry", PROCUREMENT_CONTRACT}
UNCERTAIN_CONTEXT = r"\b(?:не\s+(?:будет|состоял\w*|заключ\w*|откры\w*|приобрел\w*|купил\w*|закуп\w*|расшир\w*|увелич\w*|начал\w*|поступ\w*|выш\w*|запусти\w*|заверш\w*|подал\w*|зарегистр\w*|включ\w*|расторг\w*)|отказ\w*|отмен\w*|планиру\w*|намерен\w*|предлага\w*|может\s+|если\s+|ранее\s+|лет\s+назад|в\s+прошлом\s+году|будет\s+|запустит\w*|откроет\w*|построит\w*|расширит\w*)"


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Text
    credit: bool = False
    purpose: Text


class Conditions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patterns: list[str] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)
    required_features: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_patterns(self):
        for pattern in self.patterns + self.excluded:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"Некорректное регулярное выражение: {pattern}") from exc
        if set(self.patterns) & set(self.excluded):
            raise ValueError("Условие и исключение совпадают")
        return self

    def matches(self, evidence, attributes):
        return (all(re.search(pattern, evidence) for pattern in self.patterns)
                and not any(re.search(pattern, evidence) for pattern in self.excluded)
                and all(attributes.get(feature) is True for feature in self.required_features))


class Secondary(Conditions):
    product_id: Text
    reason: Text
    checks: list[str] = Field(default_factory=list)
    product: str | None = None
    credit: bool = False

    @model_validator(mode="after")
    def require_condition(self):
        if not (self.patterns or self.required_features):
            raise ValueError("Дополнительный продукт требует подтверждающего условия")
        return self


class Rule(Conditions):
    model_config = ConfigDict(extra="forbid")
    id: Text
    event_type: Text
    verification_status: Literal["verified"]
    type: Literal["product", "risk"]
    product: Text | None = None
    reason: Text | None = None
    name: Text | None = None
    category: Category | None = None
    product_id: Text | None = None
    priority: Priority = "medium"
    sources: list[str] = Field(default_factory=list)
    support: Support = "existing"
    limitation: str | None = None
    checks: list[str] = Field(default_factory=list)
    secondary: list[Secondary] = Field(default_factory=list)
    contract_terms: Conditions | None = None
    risk_hold: bool = False
    legacy: bool = False
    credit: bool = False

    def applies(self, candidate, evidence):
        if candidate.status != self.verification_status:
            return False
        if candidate.attributes.get("stage") == "cancelled" and self.type != "risk":
            return False
        if candidate.event_type == PROCUREMENT_CONTRACT:
            if candidate.attributes.get("channel") != "contract_snapshot":
                return False
            if self.contract_terms:
                return not re.search(UNCERTAIN_CONTEXT, evidence) and self.contract_terms.matches(evidence, candidate.attributes)
        if candidate.event_type != self.event_type:
            return False
        # Existing verified tender/court inputs retain their established contract.
        if self.legacy and not candidate.attributes.get("channel"):
            return True
        if self.support == "data_required":
            return False
        if self.legacy and not self.patterns and not self.required_features:
            return True
        return not re.search(UNCERTAIN_CONTEXT, evidence) and self.matches(evidence, candidate.attributes)


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    products: dict[str, Product]
    rules: list[Rule]
    financial_thresholds: dict[str, float] = Field(default_factory=dict)
    max_evidence_age_days: int = Field(default=365, gt=0)
    max_news_age_days: int = Field(default=180, gt=0)

    @model_validator(mode="after")
    def validate_catalog(self):
        from typing import get_args
        from ml.news_parser import EventType

        supported_types = set(get_args(EventType)) | STRUCTURED_TYPES | {"construction_tender_won"}
        features = {"revenue_growth", "profit_growth", "receivables_growth", "inventory_growth",
                    "cost_growth", "revenue_decline", "registration", "first_participation",
                    "multiple_wins", "bankruptcy_filing", "supplier_registry", "cash_gap", "free_cash",
                    "secured_application", "contract_active", "contract_completed"}
        if len({r.id for r in self.rules}) != len(self.rules):
            raise ValueError("Повторяющийся id правила")
        for rule in self.rules:
            if rule.event_type not in supported_types or not all((rule.name, rule.category, rule.sources, rule.reason, rule.product_id)):
                raise ValueError(f"{rule.id}: неполное правило или неизвестный тип события")
            if rule.product_id not in self.products or any(s.product_id not in self.products for s in rule.secondary):
                raise ValueError(f"{rule.id}: неизвестный продукт")
            if rule.product != self.products[rule.product_id].name:
                raise ValueError(f"{rule.id}: название продукта отличается от каталога")
            if (not rule.legacy and not (rule.patterns or rule.required_features)
                    or rule.support in ("normalized_input", "data_required") and not rule.limitation):
                raise ValueError(f"{rule.id}: не определён способ распознавания или ограничение")
            conditions = [rule, *rule.secondary, *([rule.contract_terms] if rule.contract_terms else [])]
            if any(set(c.required_features) - features for c in conditions):
                raise ValueError(f"{rule.id}: неизвестный признак")
            if rule.contract_terms and not (rule.contract_terms.patterns and rule.contract_terms.required_features):
                raise ValueError(f"{rule.id}: для контракта нужны цитата и статус")
            if rule.risk_hold and rule.type != "risk":
                raise ValueError(f"{rule.id}: приостановка относится только к рискам")
            rule.credit = self.products[rule.product_id].credit
            if not rule.legacy:
                rule.reason = f"{rule.name}. {self.products[rule.product_id].purpose} Потребность необходимо подтвердить."
            for extra in rule.secondary:
                extra.product = self.products[extra.product_id].name
                extra.credit = self.products[extra.product_id].credit
                extra.reason = self.products[extra.product_id].purpose + " Применимость нужно уточнить."
        if set(self.financial_thresholds) != {"revenue_growth", "profit_growth", "receivables_growth",
                                               "inventory_growth", "cost_growth", "revenue_decline"}:
            raise ValueError("Неполный или неизвестный набор финансовых порогов")
        if any(not 0 < value <= 100 for value in self.financial_thresholds.values()):
            raise ValueError("Финансовые пороги должны быть в диапазоне (0, 100]")
        return self


def load_catalog(path=Path(__file__).resolve().parents[2] / "configs/triggers.yaml"):
    import yaml

    return Catalog.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def load_rules(path=Path(__file__).resolve().parents[2] / "configs/triggers.yaml"):
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if "products" in data:
        return Catalog.model_validate(data).rules
    # Compatibility with older stand-alone rule files.
    rules = [Rule.model_validate(item) for item in data["rules"]]
    if len({rule.id for rule in rules}) != len(rules):
        raise ValueError("Повторяющийся id правила")
    return rules


def triggers_for(candidate: Candidate, rules):
    evidence = normalize_text(candidate.evidence or "")
    matches = [rule for rule in rules if rule.applies(candidate, evidence)]
    grouped = {}
    rank = {"low": 0, "medium": 1, "high": 2}
    for rule in matches:
        key = (rule.type, rule.product_id or rule.id)
        if key in grouped:
            trigger = grouped[key]
            trigger.matched_rule_ids.append(rule.id)
            trigger.situations.append(rule.name or rule.id)
            if rule.category and rule.category not in trigger.categories:
                trigger.categories.append(rule.category)
            trigger.risk_hold |= rule.risk_hold
            trigger.checks = list(dict.fromkeys(trigger.checks + rule.checks))
            if rank[rule.priority] > rank[trigger.priority]:
                trigger.priority = rule.priority
            continue
        grouped[key] = Trigger(type=rule.type, product=rule.product, rule_id=rule.id,
                               reason=rule.reason or candidate.reason, product_id=rule.product_id,
                               situation=rule.name, category=rule.category, priority=rule.priority,
                               categories=[rule.category] if rule.category else [],
                               matched_rule_ids=[rule.id], situations=[rule.name or rule.id],
                               checks=rule.checks.copy(), credit=rule.credit, risk_hold=rule.risk_hold)
    if any(rule.secondary for rule in matches) and not re.search(UNCERTAIN_CONTEXT, evidence):
        used = {rule.product_id for rule in matches}
        for rule in matches:
            trigger = grouped[rule.type, rule.product_id or rule.id]
            for extra in rule.secondary:
                if extra.product_id in used or not extra.matches(evidence, candidate.attributes):
                    continue
                trigger.additional.append(Recommendation(product_id=extra.product_id, product=extra.product or extra.product_id,
                                                          reason=extra.reason, checks=extra.checks, credit=extra.credit))
                used.add(extra.product_id)
    return list(grouped.values())
