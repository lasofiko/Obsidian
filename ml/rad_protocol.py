"""Извлечение решения из очно-заочного протокола РАД."""

import re
from datetime import date

from ml.classifier import EVENT_TYPE, TenderFacts
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key
from ml.validator import (
    INN, OTHER_LOTS, RAD_COMPANY_AND_INN, RAD_PURCHASE, RAD_SUBJECT, WINNER,
    _lot_references, confirms_construction_works, rad_single_lot, winner_registry_name,
)

TITLE = re.compile(r"\bподведению\s+итогов\s+закупочной\s+процедуры\b", re.I)
NOTICE_TITLE = re.compile(r"^извещение\s+(?:о\s+проведении\s+закупки|[0-9]{11}|[0-9]{19})\b", re.I | re.M)
REVIEW_TITLE = re.compile(r"\bпо\s+рассмотрению\s+(?:общих\s+частей\s+)?заявок\b", re.I)
DRAFT_TITLE = re.compile(r"(?im)^\s*(?:проект\s+(?:итогового\s+)?протокола|черновик)\b")
DECISIONS = re.compile(r"^решение\s+закупочной\s+комиссии\s*:", re.I | re.M)
WINNER_DECISION = re.compile(
    r"по\s+результатам\s+ранжировки\s+заявок\s+"
    r"признать\s+победителем\s+запроса\s+цен\s*:\s*",
    re.I,
)
CONFLICT = re.compile(
    r"победител\w*\s+не\s+(?:определ[её]н\w*|признан\w*)"
    r"|(?:закупку|запрос\s+цен)\s+признать\s+несостоявш\w*"
    r"|\bрешение\s+об\s+отказе\s+от\s+(?:дальнейшего\s+)?проведения\s+(?:закупки|закупочной\s+процедуры)\b",
    re.I,
)
SIGNED = re.compile(
    r"^дата\s+подписания\s+протокола\s*:\s*(\d{2})\.(\d{2})\.(\d{4})\b",
    re.I | re.M,
)
WINNER_SECTION_END = re.compile(r"\bна\s+право\s+заключения\b|^\s*\d+\.\s", re.I | re.M)


class ProtocolMetadataError(ValueError):
    """The document and its source metadata do not establish an unambiguous result."""


def protocol_lots(protocol: dict) -> set[str]:
    participants = protocol.get("participants", [])
    if not isinstance(participants, list) or any(
        not isinstance(row, dict)
        or type(row.get("lot_number")) not in (str, int, type(None))
        or any(row.get(key) is not None and not isinstance(row[key], str) for key in ("inn", "name"))
        for row in participants
    ):
        raise ProtocolMetadataError("Некорректный состав участников в metadata.protocol")
    return {normalize_lot(str(row["lot_number"])) for row in participants if row.get("lot_number")}


def check_protocol_metadata(protocol: dict, facts: TenderFacts, *, resolved_inn: str | None = None) -> None:
    if protocol.get("purchase_number") not in (None, facts.purchase_number):
        raise ProtocolMetadataError("Номер закупки в документе противоречит metadata.protocol")
    lots = protocol_lots(protocol)
    if lots and lots != {normalize_lot(facts.lot)}:
        raise ProtocolMetadataError("Лот в документе противоречит metadata.protocol")
    if facts.outcome != "won":
        return
    inn = resolved_inn or facts.inn
    names = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    if any(
        row.get("role") == "winner" and (
            row.get("inn") and inn and row["inn"] != inn
            or row.get("name") and company_name_key(row["name"]) not in names
        )
        for row in protocol.get("participants", [])
    ):
        raise ProtocolMetadataError("Победитель в документе противоречит metadata.protocol")


def rad_source_lot(protocol: dict, purchase: str, winner_inn: str) -> str | None:
    if (not isinstance(protocol, dict) or protocol.get("kind") != "final"
            or protocol.get("representation") != "docx" or protocol.get("purchase_number") != purchase):
        return None
    participants = protocol.get("participants")
    if not isinstance(participants, list) or not all(isinstance(item, dict) for item in participants):
        return None
    bidders = [item for item in participants if item.get("role") in ("winner", "participant")]
    if any(not isinstance(item.get("lot_number"), str) for item in bidders):
        return None
    lots = {item["lot_number"] for item in bidders}
    if len(lots) != 1:
        return None
    lot, = lots
    winners = [item.get("inn") for item in bidders if item["role"] == "winner"]
    if winners == [winner_inn] and re.fullmatch(r"[1-9][0-9]{0,8}", lot):
        return lot
    return None


def _decision_lot(protocol: dict, purchase: str, winner_inn: str, scope: str) -> str:
    normalized = normalize_lot(scope)
    text_lots = _lot_references(normalized)
    if len(text_lots) > 1 or OTHER_LOTS.search(normalized):
        raise ProtocolMetadataError("В тексте не определён единственный лот решения РАД")
    source_lot = rad_source_lot(protocol, purchase, winner_inn)
    if source_lot:
        if text_lots - {source_lot}:
            raise ProtocolMetadataError("Лот в документе противоречит metadata.protocol")
        return source_lot
    if protocol.get("representation") == "docx":
        raise ProtocolMetadataError("Победитель и лот DOCX не подтверждены metadata.protocol")
    if text_lots:
        return next(iter(text_lots))
    if rad_single_lot(scope):
        return "1"
    raise ProtocolMetadataError("В тексте и metadata.protocol не определён лот решения РАД")


def extract_rad_protocol(text: str, *, protocol: dict | None = None) -> TenderFacts | None:
    header = text[:1000]
    if DRAFT_TITLE.search(header):
        return TenderFacts(outcome="uncertain")
    if not TITLE.search(header):
        if NOTICE_TITLE.search(header) or REVIEW_TITLE.search(header):
            return TenderFacts(outcome="uncertain")
        return None

    heading = DECISIONS.search(text)
    if not heading:
        return None
    decisions = text[heading.end():]
    decision = WINNER_DECISION.search(decisions)
    if not decision:
        return TenderFacts(outcome="uncertain") if CONFLICT.search(decisions) else None
    if len(WINNER.findall(" ".join(decisions.casefold().split()))) != 1 or CONFLICT.search(decisions):
        return TenderFacts(outcome="uncertain")

    winner = RAD_COMPANY_AND_INN.match(decisions, decision.end())
    subject = RAD_SUBJECT.search(text, 0, heading.start())
    purchases = list(RAD_PURCHASE.finditer(text, 0, heading.start()))
    if len(purchases) > 1:
        return TenderFacts(outcome="uncertain")
    if not winner or not subject or not purchases or subject.end() >= purchases[0].start():
        return None
    boundary = WINNER_SECTION_END.search(decisions, winner.end())
    winner_details = decisions[winner.start():boundary.start() if boundary else len(decisions)]
    if set(INN.findall(winner_details)) != {winner["inn"]}:
        return TenderFacts(outcome="uncertain")
    scope = text[subject.start():purchases[0].end()]
    purchase = purchases[0]["number"]
    lot = _decision_lot(protocol or {}, purchase, winner["inn"], scope)
    if not confirms_construction_works(scope):
        return TenderFacts(outcome="irrelevant")

    signed = SIGNED.search(text, 0, heading.start())
    event_date = None
    if signed:
        day, month, year = map(int, signed.groups())
        try:
            event_date = date(year, month, day)
        except ValueError:
            return TenderFacts(outcome="uncertain")
    return TenderFacts(
        outcome="won", event_type=EVENT_TYPE, purchase_number=purchase, lot=lot,
        event_date=event_date, date_evidence=signed[0] if signed else None,
        company_name=winner["name"], inn=winner["inn"],
        scope_evidence=scope,
        evidence=decisions[decision.start():winner.end()],
        identity_evidence=winner[0],
    )
