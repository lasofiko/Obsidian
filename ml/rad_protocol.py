"""Извлечение решения из очно-заочного протокола РАД."""

import re
from datetime import date

from ml.classifier import EVENT_TYPE, TenderFacts
from ml.validator import (
    INN, LOT_REFERENCE, OTHER_LOTS, RAD_COMPANY_AND_INN, RAD_PURCHASE, RAD_SUBJECT, WINNER,
    confirms_construction_works, rad_single_lot,
)
from ml.deduplicator import normalize_lot

TITLE = re.compile(r"\bподведению\s+итогов\s+закупочной\s+процедуры\b", re.I)
DECISIONS = re.compile(r"^решение\s+закупочной\s+комиссии\s*:", re.I | re.M)
WINNER_DECISION = re.compile(
    r"по\s+результатам\s+ранжировки\s+заявок\s+"
    r"признать\s+победителем\s+запроса\s+цен\s*:\s*",
    re.I,
)
CONFLICT = re.compile(
    r"победител\w*\s+не\s+(?:определ[её]н\w*|признан\w*)"
    r"|(?:закупку|запрос\s+цен)\s+признать\s+несостоявш\w*",
    re.I,
)
SIGNED = re.compile(
    r"^дата\s+подписания\s+протокола\s*:\s*(\d{2})\.(\d{2})\.(\d{4})\b",
    re.I | re.M,
)
WINNER_SECTION_END = re.compile(r"\bна\s+право\s+заключения\b|^\s*\d+\.\s", re.I | re.M)


def rad_source_lot(protocol, purchase: str, winner_inn: str) -> str | None:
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


def extract_rad_protocol(text: str, *, protocol=None) -> TenderFacts | None:
    if not TITLE.search(text[:1000]):
        return None

    heading = DECISIONS.search(text)
    if not heading:
        return None
    decisions = text[heading.end():]
    decision = WINNER_DECISION.search(decisions)
    if not decision:
        return None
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
    lot = rad_source_lot(protocol, purchase, winner["inn"])
    if lot is None:
        if (isinstance(protocol, dict) and protocol.get("representation") == "docx") or not rad_single_lot(scope):
            return TenderFacts(outcome="uncertain")
        lot = "1"
    else:
        subject_text = normalize_lot(scope)
        declared_lots = {marked or number for marked, number in LOT_REFERENCE.findall(subject_text)}
        if declared_lots - {lot} or OTHER_LOTS.search(subject_text):
            return TenderFacts(outcome="uncertain")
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
