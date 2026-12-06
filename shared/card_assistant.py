"""Contract for the read-only assistant. The client sends identifiers and a question."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, model_validator

Reference = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
DocumentId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class AssistantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["overview", "event", "recommendation", "candidate"]
    question: Question
    reference: Reference | None = None
    document_id: DocumentId | None = None
    source_name: DocumentId | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.kind != "overview") != (self.reference is not None):
            raise ValueError("Для карточки требуется стабильный идентификатор")
        if self.kind == "candidate" and not (self.document_id and self.source_name):
            raise ValueError("Для результата проверки требуются ID и название источника")
        if self.kind != "candidate" and (self.document_id or self.source_name):
            raise ValueError("Реквизиты документа используются только для результата проверки")
        return self


class Citation(BaseModel):
    quote: str = Field(min_length=1, max_length=2400)
    source_url: HttpUrl
    name: str | None = None


class Explanation(BaseModel):
    mode: Literal["card", "navigation", "insufficient"]
    answer: str = Field(max_length=4000)
    citations: list[Citation] = Field(default_factory=list, max_length=5)
    model_used: bool = False
    model_summary: str | None = Field(default=None, max_length=1600)
