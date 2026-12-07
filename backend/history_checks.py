"""Recheck specific false positives using the evidence saved at publication."""

import json
import re

from pydantic import ValidationError

from backend.models.contracts import Candidate, RawDocument
from backend.signal_inputs import (
    BANKRUPTCY_APPLICATION, BANKRUPTCY_FILED, HOSTS, OfficialSignal,
)
from ml.classifier import EVENT_TYPE, TenderFacts
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key, is_valid_inn, normalize_text
from ml.news_parser import NEGATED_PRODUCTION_ACTION, NewsEvent, _validate_evidence
from ml.rad_protocol import ProtocolMetadataError, protocol_lots, rad_source_lot
from ml.validator import INN, UNCONFIRMED_TENDER_IDENTITY, _winner_references, validate_protocol
from shared.contracts import LocatedEvidence, RawRecord

TENDER_KEY = re.compile(r"eis:([0-9]{11}|[0-9]{19}):(.{1,48})")
UNFILED = r"(?:не\s+(?:(?:был[оаи]?|будет|успел\w*|смог\w*)\s+)?пода\w*|будет\s+подан[оаы]?)"
NOT_FILED = re.compile(
    rf"\b{BANKRUPTCY_APPLICATION}\s+(?:еще\s+)?{UNFILED}\b"
    rf"|\b{UNFILED}\s+(?:в\s+суд\s+)?{BANKRUPTCY_APPLICATION}\b"
    rf"|\bотказано\s+в\s+принятии\s+{BANKRUPTCY_APPLICATION}\b"
)
WITHDRAWN = re.compile(
    rf"\b{BANKRUPTCY_APPLICATION}\s+(?:было\s+)?(?:отозвано|возвращено)\b"
)
LINKED_WITHDRAWAL = re.compile(
    rf"[.!?,;:\s]+(?:(?:но|и|затем|позже|впоследствии)\s+)?(?:это\s+)?"
    rf"(?:{BANKRUPTCY_APPLICATION}|заявление)\s+(?:было\s+)?(?:отозвано|возвращено)\b"
)
POSSIBLE_PRODUCTION_ACTION = re.compile(
    r"\b(?:откр\w*|запу[сщ]\w*|ввод\w*|вве\w*|нача\w*|расшир\w*|увелич\w*|модерниз\w*|"
    r"закуп\w*|приобр\w*|автоматиз\w*|попол\w*|строи\w*|постро\w*|переш\w*|переход\w*|заверш\w*)\b"
)


def historical_rejection(candidate: Candidate, record: RawRecord) -> str | None:
    """Return a known rejection reason. An inconclusive check leaves the source alone."""
    if candidate.status != "verified" or not candidate.evidence:
        return None
    document = RawDocument(document_id=record.source_record_id, text=record.text,
                           source={"name": record.source, "url": record.source_url})
    if not candidate.evidence_matches(document):
        return None
    document_type = record.metadata.get("document_type")
    if document_type == "news_event":
        return _news_rejection(candidate, record, document)
    if document_type == "structured_signal" and candidate.event_type == "bankruptcy_filing":
        return _bankruptcy_rejection(candidate, record)
    if candidate.event_type == EVENT_TYPE:
        return _tender_rejection(candidate, record)
    return None


def _news_rejection(candidate, record, document):
    try:
        event = NewsEvent.model_validate_json(json.dumps(record.metadata.get("news_event")))
    except ValidationError:
        return None
    if (event.event_type, event.inn, event.event_date, event.evidence) != (
        candidate.event_type, candidate.inn, candidate.event_date, candidate.evidence
    ):
        return None
    try:
        _validate_evidence(document, event)
    except ValueError as exc:
        # Older inputs can be incomplete. Act only on the newly checked contradiction.
        remainder = NEGATED_PRODUCTION_ACTION.sub(" ", normalize_text(event.evidence))
        if (str(exc) == "цитата содержит отрицание действия"
                and not POSSIBLE_PRODUCTION_ACTION.search(remainder)):
            return "В исходной новости действие отрицается"
    return None


def _bankruptcy_rejection(candidate, record):
    try:
        signal = OfficialSignal.model_validate(record.metadata.get("signal"))
    except ValidationError:
        return None
    if (signal.kind, signal.inn, signal.event_date, signal.evidence) != (
        candidate.event_type, candidate.inn, candidate.event_date, candidate.evidence
    ):
        return None
    if record.source_url.scheme != "https" or record.source_url.host not in HOSTS[signal.kind]:
        return None
    quote = company_name_key(signal.evidence)
    unfiled = list(NOT_FILED.finditer(quote))
    filings = [
        filing for filing in BANKRUPTCY_FILED.finditer(quote)
        if not any(filing.start() < negative.end() and negative.start() < filing.end() for negative in unfiled)
    ]
    no_filing = not filings and (unfiled or WITHDRAWN.search(quote))
    # A directly linked withdrawal can cancel a single filing. Mixed reports
    # may describe different applications and cannot justify automatic removal.
    linked_withdrawal = not unfiled and len(filings) == 1 and LINKED_WITHDRAWAL.match(quote, filings[0].end())
    if no_filing or linked_withdrawal:
        return "Цитата не подтверждает подачу действующего заявления о банкротстве"
    return None


def _metadata_disagrees(protocol, purchase, lot, inn):
    if not isinstance(protocol, dict) or protocol.get("purchase_number") != purchase:
        return False
    if protocol.get("kind") not in (None, "final"):
        return False
    try:
        lots = protocol_lots(protocol)
    except ProtocolMetadataError:
        return False
    for participant in protocol.get("participants", []):
        if participant.get("role") != "winner":
            continue
        participant_lot = participant.get("lot_number")
        # An unlabelled winner is usable only if the metadata describes a single lot.
        if participant_lot is None and lots - {lot}:
            continue
        if participant_lot is not None and normalize_lot(str(participant_lot)) != lot:
            continue
        source_inn = participant.get("inn")
        if source_inn and source_inn != inn and is_valid_inn(source_inn):
            return True
    return False


def _tender_rejection(candidate, record):
    key = TENDER_KEY.fullmatch(candidate.event_key or "")
    if not key:
        return None
    purchase, lot = key[1], normalize_lot(key[2])
    protocol = record.metadata.get("protocol")
    if _metadata_disagrees(protocol, purchase, lot, candidate.inn):
        return "ИНН победителя противоречит метаданным итогового протокола"

    company = company_name_key(candidate.company_name)
    names, _ = _winner_references(candidate.evidence, company_name=candidate.company_name)
    decision_inns = {inn for name, inn in names if name == company and inn and is_valid_inn(inn)}
    if decision_inns and decision_inns != {candidate.inn}:
        return "ИНН в решении комиссии противоречит ИНН опубликованного победителя"

    proof = {}
    for kind in ("decision", "identity", "scope"):
        quotes = {item.quote for item in candidate.evidence_items
                  if isinstance(item, LocatedEvidence) and item.kind == kind}
        if len(quotes) != 1:
            return None
        proof[kind], = quotes
    if set(INN.findall(proof["identity"])) != {candidate.inn}:
        return None
    facts = TenderFacts(outcome="won", purchase_number=purchase, lot=lot, company_name=candidate.company_name,
                        inn=candidate.inn, evidence=proof["decision"], identity_evidence=proof["identity"],
                        scope_evidence=proof["scope"], revision=candidate.revision)
    source_lot = rad_source_lot(protocol, purchase, candidate.inn) if record.source_url.host == "tender.lot-online.ru" else None
    validation = validate_protocol(record.text, facts, source_lot=source_lot)
    if validation.error and (
        validation.error == UNCONFIRMED_TENDER_IDENTITY
        or validation.error.startswith("В лоте найдены одноимённые участники")
    ):
        return validation.error
    return None
