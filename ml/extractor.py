"""Получение решения по первому сценарию FactScope из одного протокола."""

from collections.abc import Callable, Iterable

from backend.models.contracts import Candidate, RawDocument
from ml.classifier import EVENT_TYPE, ClassificationError, TenderFacts, classify_protocol
from ml.court_act import extract_court_act
from ml.deduplicator import EventIdentity, KnownEvent, find_duplicate_keys, normalize_lot, tender_event_key
from ml.entity_resolver import CompanyLookup, CompanyQuery, CompanyRegistry, resolve_company
from ml.rad_protocol import (
    ProtocolMetadataError, check_protocol_metadata, extract_rad_protocol, protocol_lots, rad_source_lot,
)
from ml.registry import FnsRegistry
from ml.validator import CancellationTarget, validate_protocol, validate_separate_cancellation, winner_registry_name
from ml.yantar_protocol import extract_yantar_protocol
from shared.contracts import LocatedEvidence


def extract_candidate(
    document: RawDocument,
    *,
    lookup_company: CompanyLookup | None = None,
    registry: CompanyRegistry | None = None,
    known_events: Iterable[KnownEvent] = (),
    classify: Callable[[str], TenderFacts] | None = None,
    cancellation_target: CancellationTarget | None = None,
    raise_on_dependency_error: bool = False,
) -> Candidate:
    """Обрабатывает документ, используя локальный снимок МСП по умолчанию."""
    metadata = getattr(document, "metadata", {})
    if metadata.get("document_type") == "court_act":
        if registry is None and lookup_company is None:
            registry = FnsRegistry()
        return extract_court_act(document, registry=registry, lookup=lookup_company,
                                 raise_on_dependency_error=raise_on_dependency_error)
    archive = metadata.get("archive")
    if ("card" in metadata or "notice" in metadata) and isinstance(archive, dict) and archive.get("format") == "html":
        return Candidate(status="unverified", reason="Карточка закупки не заменяет оригинал итогового протокола")
    protocol = metadata.get("protocol")
    source_lot = None
    try:
        if protocol is not None and not isinstance(protocol, dict):
            raise ProtocolMetadataError("Некорректный формат metadata.protocol")
        protocol = protocol or {}
        if protocol.get("representation") == "structured":
            raise ProtocolMetadataError("Для подтверждения нужен оригинал протокола")
        kind = protocol.get("kind")
        if cancellation_target is not None or kind == "cancellation":
            return _extract_separate_cancellation(document, protocol, cancellation_target)
        if kind not in (None, "final"):
            raise ProtocolMetadataError("Метаданные не подтверждают итоговый протокол")
        facts = None
        if document.source.url.host == "tender.lot-online.ru":
            facts = extract_rad_protocol(document.text, protocol=protocol)
            if facts and facts.outcome == "won":
                source_lot = rad_source_lot(protocol, facts.purchase_number, facts.inn)
        elif (document.source.url.scheme == "https"
              and document.source.url.host in {"rosseti-yantar.ru", "www.rosseti-yantar.ru"}
              and protocol.get("representation") in (None, "pdf")
              and (document.source.url.path or "").casefold().endswith(".pdf")):
            facts = extract_yantar_protocol(document.text)
        if facts is None:
            facts = (classify or classify_protocol)(document.text)
        if protocol and facts.outcome in ("won", "cancelled"):
            check_protocol_metadata(protocol, facts)
    except ProtocolMetadataError as exc:
        return Candidate(status="unverified", reason=str(exc))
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
            evidence_items=[LocatedEvidence.from_text(
                "cancellation", validation.cancellation, document.source.url, document.text,
                start=validation.cancellation_start,
            )],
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
    if protocol and facts.inn is None:
        try:
            check_protocol_metadata(protocol, facts, resolved_inn=company.inn)
        except ProtocolMetadataError as exc:
            return Candidate(status="unverified", reason=str(exc), event_key=key, revision=revision,
                             event_type=EVENT_TYPE, inn=company.inn, company_name=company.name,
                             evidence=facts.evidence)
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
    quotes = [("decision", facts.evidence), ("identity", facts.identity_evidence), ("scope", facts.scope_evidence)]
    if facts.event_date:
        quotes.append(("date", facts.date_evidence or facts.scope_evidence))
    return Candidate(
        status="verified", reason="Победитель подтверждён протоколом, ИНН найден в локальном реестре МСП",
        event_key=key, revision=revision, event_type=EVENT_TYPE,
        inn=company.inn, company_name=company.name,
        description=f"Победитель строительной закупки № {facts.purchase_number}, лот {facts.lot} — {company.name}.",
        event_date=facts.event_date,
        evidence=facts.evidence,
        evidence_items=[LocatedEvidence.from_text(
                            kind, quote, document.source.url, document.text,
                            start=validation.identity_start if kind == "identity" else None,
                        )
                        for kind, quote in quotes if quote],
    )


def _extract_separate_cancellation(
    document: RawDocument, protocol: dict, target: CancellationTarget | None,
) -> Candidate:
    if target is None:
        return Candidate(status="unverified", reason="Нет связи с опубликованным решением и ревизией события")
    lots = protocol_lots(protocol)
    if (
        protocol.get("kind") not in (None, "cancellation")
        or protocol.get("purchase_number") not in (None, target.purchase_number)
        or lots and lots != {normalize_lot(target.lot)}
    ):
        return Candidate(status="unverified", reason="Метаданные противоречат связи с опубликованным решением")
    validation = validate_separate_cancellation(document.text, target)
    if validation.error:
        return Candidate(status="unverified", reason=validation.error)
    return Candidate(
        status="cancelled", reason="Подтверждена отмена итогового решения по лоту",
        event_key=tender_event_key(target.purchase_number, target.lot),
        revision=validation.revision, evidence=validation.cancellation,
        evidence_items=[LocatedEvidence.from_text(
            "cancellation", validation.cancellation, document.source.url, document.text,
            start=validation.cancellation_start,
        )],
    )
