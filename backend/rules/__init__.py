from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.models.contracts import Candidate, Text
from backend.models.event import Trigger


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Text
    event_type: Text
    verification_status: Literal["verified"]
    type: Literal["product", "risk"]
    product: Text | None = None
    reason: Text | None = None


def load_rules(path=Path(__file__).resolve().parents[2] / "configs/triggers.yaml"):
    import yaml

    rules = [Rule.model_validate(item) for item in yaml.safe_load(path.read_text())["rules"]]
    if len({rule.id for rule in rules}) != len(rules):
        raise ValueError("Повторяющийся id правила")
    return rules


def triggers_for(candidate: Candidate, rules):
    return [
        Trigger(type=rule.type, product=rule.product, rule_id=rule.id,
                reason=rule.reason or candidate.reason)
        for rule in rules
        if rule.event_type == candidate.event_type and rule.verification_status == candidate.status
    ]
