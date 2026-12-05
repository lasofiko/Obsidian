from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from backend.models.event import Source

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Inn = Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]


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

    @model_validator(mode="after")
    def check_fields(self):
        if self.status in ("verified", "cancelled") and not (self.event_key and self.evidence):
            raise ValueError("Подтверждение и отмена требуют event_key и evidence")
        if self.status == "verified" and not all(
            (self.event_type, self.inn, self.company_name, self.description)
        ):
            raise ValueError("Для публикации нужны тип события, ИНН, название и описание")
        return self
