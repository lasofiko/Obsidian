from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, HttpUrl, JsonValue, StringConstraints, model_validator

from backend.models.event import Source
from shared.contracts import Evidence, EvidenceItem, LocatedEvidence

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Inn = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]
PRIMARY_EVIDENCE_KINDS = {"verified": "decision", "cancelled": "cancellation"}


class RawDocument(BaseModel):
    document_id: Text
    source: Source
    text: Text


class Candidate(BaseModel):
    status: Literal["verified", "unverified", "cancelled"]
    reason: Text
    event_key: Text | None = None
    revision: int = Field(default=1, ge=1)
    event_type: Text | None = None
    inn: Inn | None = None
    company_name: Text | None = None
    description: Text | None = None
    event_date: date | None = None
    evidence: Text | None = None
    evidence_items: list[EvidenceItem] = Field(default_factory=list)
    attributes: dict[str, JsonValue] = Field(default_factory=dict)

    def evidence_matches(self, document: RawDocument) -> bool:
        kind = PRIMARY_EVIDENCE_KINDS.get(self.status)
        located = [item for item in self.evidence_items if isinstance(item, LocatedEvidence)]
        if located and kind and not any(item.kind == kind and item.quote == self.evidence for item in located):
            return False
        return (
            (not self.evidence or self.evidence in document.text)
            and all(item.matches(document.source.url, document.text) for item in self.evidence_items)
        )

    def publication_evidence(self, source_url: HttpUrl | str) -> list[dict]:
        items = self.evidence_items or ([Evidence(source_url=source_url, quote=self.evidence)] if self.evidence else [])
        return [item.model_dump(mode="json") for item in items]

    @model_validator(mode="after")
    def check_fields(self):
        if self.status in ("verified", "cancelled") and not (self.event_key and self.evidence):
            raise ValueError("Подтверждение и отмена требуют event_key и evidence")
        if self.status == "verified" and not all(
            (self.event_type, self.inn, self.company_name, self.description)
        ):
            raise ValueError("Для публикации нужны тип события, ИНН, название и описание")
        return self
