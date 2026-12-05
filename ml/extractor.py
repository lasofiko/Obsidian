"""Получение решения по первому сценарию FactScope из одного протокола."""

from collections.abc import Callable, Iterable

from backend.models.contracts import Candidate, RawDocument
from ml.classifier import EVENT_TYPE, ClassificationError, TenderFacts, classify_protocol
from ml.deduplicator import EventIdentity, KnownEvent, find_duplicate_keys, normalize_lot, tender_event_key
from ml.entity_resolver import CompanyLookup, CompanyQuery, CompanyRegistry, resolve_company
from ml.rad_protocol import extract_rad_protocol, rad_source_lot
from ml.registry import FnsRegistry
from ml.validator import validate_protocol, winner_registry_name


def extract_candidate(
    document: RawDocument,
    *,
    lookup_company: CompanyLookup | None = None,
    registry: CompanyRegistry | None = None,
    known_events: Iterable[KnownEvent] = (),
    classify: Callable[[str], TenderFacts] | None = None,
    raise_on_dependency_error: bool = False,
) -> Candidate:
    """Обрабатывает протокол, используя локальный снимок МСП по умолчанию."""
    source_lot = None
    try:
        facts = None
        if document.source.url.host == "tender.lot-online.ru":
            protocol = getattr(document, "metadata", {}).get("protocol")
            facts = extract_rad_protocol(document.text, protocol=protocol)
            if facts and facts.outcome == "won":
                source_lot = rad_source_lot(protocol, facts.purchase_number, facts.inn)
        if facts is None:
            facts = (classify or classify_protocol)(document.text)
    except ClassificationError as exc:
        if raise_on_dependency_error:
            raise
        return Candidate(status="unverified", reason=str(exc))

    if facts.outcome == "irrelevant":
        return Candidate(status="unverified", reason="Документ вне сценария строительной закупки")
    if facts.outcome == "uncertain":
        return Candidate(status="unverified", reason="Результат закупки нельзя определить однозначно")

    validation = validate_protocol(document.text, facts, source_lot=source_lot)
    if validation.error:
        return Candidate(status="unverified", reason=validation.error)

    key = tender_event_key(facts.purchase_number, facts.lot)
    revision = validation.revision
    if validation.cancellation:
        return Candidate(
            status="cancelled", reason="В документе подтверждена отмена итогов",
            event_key=key, revision=revision, evidence=validation.cancellation,
        )

    if registry is None and lookup_company is None:
        registry = FnsRegistry()
    company, reason = resolve_company(
        CompanyQuery(facts.company_name, facts.inn, facts.company_region, facts.company_okved,
                     registered_name=winner_registry_name(facts)),
        registry=registry, lookup=lookup_company, raise_on_dependency_error=raise_on_dependency_error,
    )
    if not company:
        return Candidate(
            status="unverified", reason=reason, event_key=key, revision=revision,
            event_type=EVENT_TYPE, inn=facts.inn, company_name=facts.company_name,
            evidence=facts.evidence,
        )
    identity = EventIdentity(
        company.inn, EVENT_TYPE, facts.event_date,
        {"purchase_number": facts.purchase_number, "lot": normalize_lot(facts.lot)},
    )
    if find_duplicate_keys(identity, known_events) - {key}:
        return Candidate(
            status="unverified", reason="Событие совпадает с ранее подтверждённым по другому ключу",
            event_key=key, revision=revision, event_type=EVENT_TYPE, inn=company.inn,
            company_name=company.name, evidence=facts.evidence,
        )
    return Candidate(
        status="verified", reason="Победитель подтверждён протоколом, ИНН найден в локальном реестре МСП",
        event_key=key, revision=revision, event_type=EVENT_TYPE,
        inn=company.inn, company_name=company.name,
        description=f"Победитель строительной закупки № {facts.purchase_number}, лот {facts.lot} — {company.name}.",
        event_date=facts.event_date,
        evidence=facts.evidence,
    )
