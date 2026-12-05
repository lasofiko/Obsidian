"""Replay labelled full documents through the production worker in a test database."""

import json
import os
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.models.contracts import Candidate
from ml.entity_resolver import company_name_key
from shared.contracts import Company, Inn, RawRecord, Text

ROOT = Path(__file__).resolve().parents[1]


class LabelsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExpectedCandidate(LabelsModel):
    status: Literal["verified", "unverified", "cancelled"]
    outcome: Text
    event_key: Text | None = None
    revision: int | None = Field(default=None, ge=1)
    event_type: Text | None = None
    inn: Inn | None = None
    company_name: Text | None = None
    event_date: date | None = None
    evidence: Text | None = None
    reason_contains: Text | None = None

    @model_validator(mode="after")
    def require_checked_fields(self):
        required = {
            "verified": ("event_key", "revision", "event_type", "inn", "company_name", "evidence"),
            "cancelled": ("event_key", "revision", "evidence"),
            "unverified": ("reason_contains",),
        }
        missing = [field for field in required[self.status] if getattr(self, field) is None]
        if missing:
            raise ValueError(f"{self.status}: отсутствуют контрольные поля {', '.join(missing)}")
        return self


class ExpectedEvent(LabelsModel):
    event_key: Text
    inn: Inn
    rule_ids: list[Text] = Field(min_length=1)
    source_urls: list[HttpUrl] = Field(min_length=1)


class ExpectedNotice(LabelsModel):
    event_key: Text
    revision: int = Field(ge=1)
    kind: Text


class ReplayStep(LabelsModel):
    source: Text
    source_record_id: Text
    candidate: ExpectedCandidate | None = None
    active_events: list[ExpectedEvent]
    notifications: list[ExpectedNotice]

    @property
    def key(self):
        return self.source, self.source_record_id

    @model_validator(mode="after")
    def check_checkpoint(self):
        event_keys = {event.event_key for event in self.active_events}
        if len(event_keys) != len(self.active_events):
            raise ValueError("Активный event_key должен быть уникальным после шага")
        if any(notice.kind == "published" and notice.event_key not in event_keys
               for notice in self.notifications):
            raise ValueError("После публикации событие должно быть в active_events")
        return self


class ReplayCase(LabelsModel):
    case_id: Text
    steps: list[ReplayStep] = Field(min_length=1)

    @model_validator(mode="after")
    def check_repeats(self):
        seen = set()
        for step in self.steps:
            if (step.key in seen) != (step.candidate is None):
                raise ValueError("Повтор той же записи не должен содержать новую метку candidate")
            seen.add(step.key)
        return self


class ReplayLabels(LabelsModel):
    registry_as_of: date
    cases: list[ReplayCase] = Field(min_length=1)

    @model_validator(mode="after")
    def check_case_ids(self):
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("case_id должен быть уникальным")
        return self


def _read_jsonl(data, model):
    return [model.model_validate_json(line) for line in data.splitlines() if line.strip()]


def _validate_replay(cases, records, companies, registry_as_of):
    if not companies or len({company.inn for company in companies}) != len(companies):
        raise ValueError("Экспорт реестра должен содержать записи с уникальными ИНН")
    if {company.as_of for company in companies} != {registry_as_of}:
        raise ValueError("Дата записей реестра отличается от registry_as_of")
    registry_inns = {company.inn for company in companies}
    for case in cases:
        for step in case.steps:
            record = records.get(step.key)
            if record is None:
                raise ValueError(f"{case.case_id}: запись отсутствует в корпусе: {step.key}")
            candidate = step.candidate
            if candidate and candidate.status == "verified" and candidate.inn not in registry_inns:
                raise ValueError(f"{case.case_id}: подтверждённый ИНН отсутствует в экспорте")
            if candidate and candidate.evidence and candidate.evidence not in record.text:
                raise ValueError(f"{case.case_id}: контрольная цитата отсутствует в полном тексте")


@contextmanager
def _temporary_environment(name, value):
    previous = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


@contextmanager
def _evaluation_schema():
    from alembic import command
    from alembic.config import Config

    from backend.database.connection import postgres_engine
    from backend.repositories import registry

    schema = "ml_evaluation_" + uuid4().hex
    admin = postgres_engine()
    try:
        with admin.begin() as conn:
            if conn.scalar(text("SELECT current_database()")) != "factscope_test":
                raise ValueError("Прогон разрешён только в отдельной БД factscope_test")
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        try:
            with _temporary_environment("PGOPTIONS", f"-csearch_path={schema}"):
                registry.engine.dispose()
                try:
                    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
                    yield
                finally:
                    registry.engine.dispose()
        finally:
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        admin.dispose()


def _decision_checks(expected, actual, record):
    checked = expected.model_fields_set & {"status", "event_key", "revision", "event_type", "inn", "event_date"}
    decision = {field: getattr(expected, field) == getattr(actual, field) for field in sorted(checked)}
    if "company_name" in expected.model_fields_set:
        decision["company_name"] = company_name_key(expected.company_name or "") == company_name_key(
            actual.company_name or ""
        )
    if expected.reason_contains:
        decision["reason"] = expected.reason_contains.casefold() in actual.reason.casefold()
    evidence = None
    if "evidence" in expected.model_fields_set:
        evidence = actual.evidence is None if expected.evidence is None else bool(
            actual.evidence and actual.evidence in record.text
            and " ".join(expected.evidence.split()) in " ".join(actual.evidence.split())
            and all(item.matches(record.source_url, record.text) for item in actual.evidence_items)
        )
    return decision, evidence


def _count_publications(step, notices, counts):
    from backend.pipeline import event_id_for

    event_inns = {event.event_key: event.inn for event in step.active_events}
    expected = Counter((event_id_for(notice.event_key), event_inns[notice.event_key])
                       for notice in step.notifications if notice.kind == "published")
    actual = Counter((notice["event_id"], notice["payload"].get("inn"))
                     for notice in notices if notice["kind"] == "published")
    counts["matched"] += sum((expected & actual).values())
    counts["unexpected"] += sum((actual - expected).values())
    counts["missing"] += sum((expected - actual).values())


def _lifecycle_checks(step, events, notices):
    from backend.pipeline import event_id_for

    actual_events = {
        event["event_id"]: (event["inn"], sorted(trigger["rule_id"] for trigger in event["triggers"]),
                            sorted(source["url"] for source in event["sources"]))
        for event in events
    }
    expected_events = {
        event_id_for(event.event_key): (event.inn, sorted(event.rule_ids), sorted(map(str, event.source_urls)))
        for event in step.active_events
    }
    actual_notices = [(notice["event_id"], notice["kind"], notice["revision"]) for notice in notices]
    expected_notices = [(event_id_for(notice.event_key), notice.kind, notice.revision)
                        for notice in step.notifications]
    return {"active_events": actual_events == expected_events, "notifications": actual_notices == expected_notices}


def _run_case(case, records, companies, counts, publication_counts):
    from backend.api import routes
    from backend.processing import process_queue
    from backend.repositories.registry import import_companies

    cursor = 0
    blocked = False
    with _evaluation_schema():
        import_companies(companies, control_dataset=True)
        for step_number, step in enumerate(case.steps, 1):
            record = records[step.key]
            row = {"case_id": case.case_id, "step": step_number, "source_record_id": step.source_record_id,
                   "source_url": str(record.source_url)}
            if blocked:
                counts["blocked"] += 1
                _print({**row, "status": "blocked_by_previous_step"})
                continue
            worker = process_queue(collect=lambda: [record])
            actual = next((candidate for candidate in routes.candidates()
                           if candidate["document_id"] == step.source_record_id
                           and candidate["source"]["name"] == step.source), None)
            if worker["state"] != "finished" or actual is None:
                blocked = True
                counts["dependency"] += 1
                _print({**row, "status": "incomplete", "worker": worker})
                continue

            events = routes.events()
            notices = routes.notifications(after=cursor)
            if notices:
                cursor = notices[-1]["id"]
            lifecycle = _lifecycle_checks(step, events, notices)
            decision = {}
            evidence = None
            if step.candidate:
                candidate = Candidate.model_validate(actual["candidate"])
                decision, evidence = _decision_checks(step.candidate, candidate, record)
                lifecycle["outcome"] = actual["outcome"] == step.candidate.outcome
                counts["classified"] += 1
                counts["correct_status"] += decision["status"]
                counts["correct_decision"] += all(decision.values())
                if "inn" in decision:
                    counts["inn_checks"] += 1
                    counts["correct_inn"] += decision["inn"]
                if evidence is not None:
                    counts["evidence_checks"] += 1
                    counts["correct_evidence"] += evidence
            else:
                lifecycle["deduplicated"] = worker["processed"] == 0

            _count_publications(step, notices, publication_counts)
            counts["completed"] += 1
            mismatches = [name for checks in (decision, lifecycle) for name, passed in checks.items() if not passed]
            if evidence is False:
                mismatches.append("evidence")
            counts["matched"] += not mismatches
            _print({**row, "status": "checked", "candidate": actual["candidate"], "outcome": actual["outcome"],
                    "active_events": events,
                    "notifications": notices, "mismatches": mismatches})


def _print(payload):
    print(json.dumps(payload, ensure_ascii=False))


def evaluate_replay(records_path, labels_path, registry_path, *, case_id=None, local_only=False):
    """Return 0 for a matching replay, 1 for mismatches, and 2 for incomplete coverage."""
    counts = Counter()
    publications = Counter(matched=0, unexpected=0, missing=0)
    try:
        inputs = {name: path.read_bytes() for name, path in
                  (("records", records_path), ("labels", labels_path), ("registry", registry_path))}
        documents = _read_jsonl(inputs["records"], RawRecord)
        records = {(record.source, record.source_record_id): record for record in documents}
        if len(records) != len(documents):
            raise ValueError("В корпусе повторяются пары source и source_record_id")
        labels = ReplayLabels.model_validate_json(inputs["labels"])
        cases = [case for case in labels.cases if case_id is None or case.case_id == case_id]
        if not cases:
            raise ValueError("В разметке нет указанного case_id")
        companies = _read_jsonl(inputs["registry"], Company)
        _validate_replay(cases, records, companies, labels.registry_as_of)
        environment = _temporary_environment("TENDER_LOCAL_ONLY", "1") if local_only else nullcontext()
        with environment:
            model_mode = "local_only" if os.environ.get("TENDER_LOCAL_ONLY") == "1" else "configured"
            for case in cases:
                _run_case(case, records, companies, counts, publications)
    except OperationalError:
        _print({"status": "incomplete", "component": "postgresql", "completed_steps": counts["completed"]})
        return 2
    except (OSError, ValueError) as exc:
        _print({"status": "incomplete", "component": "replay_setup", "error": str(exc)})
        return 2

    total_steps = sum(len(case.steps) for case in cases)
    labelled_records = {step.key for case in cases for step in case.steps}
    unlabelled_records = records.keys() - labelled_records
    incomplete = total_steps != counts["completed"] or (case_id is None and bool(unlabelled_records))
    _print({
        "status": "incomplete" if incomplete else "completed",
        "mode": "worker_replay",
        "model_mode": model_mode,
        "registry_as_of": labels.registry_as_of.isoformat(),
        "input_sha256": {name: sha256(value).hexdigest() for name, value in inputs.items()},
        "coverage": {"corpus_records": len(documents), "labelled_records": len(labelled_records),
                     "unlabelled_records": len(unlabelled_records),
                     "steps": total_steps, "completed": counts["completed"],
                     "dependency_errors": counts["dependency"], "blocked_steps": counts["blocked"]},
        "classification": {"scored": counts["classified"], "correct_status": counts["correct_status"],
                           "correct_decision": counts["correct_decision"],
                           "inn_checks": counts["inn_checks"], "correct_inn": counts["correct_inn"]},
        "evidence": {"scored": counts["evidence_checks"], "correct": counts["correct_evidence"]},
        "publications": publications,
        "matched_steps": counts["matched"],
    })
    if incomplete:
        return 2
    return int(counts["matched"] != total_steps)
