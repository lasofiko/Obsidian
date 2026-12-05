"""Извлечение решения из очно-заочного протокола РАД."""

import re
from datetime import date

from ml.classifier import EVENT_TYPE, TenderFacts
from ml.validator import (
    CONSTRUCTION, INN, RAD_COMPANY_AND_INN, RAD_PURCHASE, RAD_SUBJECT, WINNER, rad_single_lot,
)

TITLE = re.compile(r"\bподведению\s+итогов\s+закупочной\s+процедуры\b", re.I)
DECISIONS = re.compile(r"^решение\s+закупочной\s+комиссии\s*:", re.I | re.M)
WINNER_DECISION = re.compile(
    r"по\s+результатам\s+ранжировки\s+заявок\s+"
    r"признать\s+победителем\s+запроса\s+цен\s*:\s*",
    re.I,
)
CONFLICT = re.compile(
    r"победител\w*\s+не\s+(?:определ[её]н\w*|признан\w*)"
    r"|(?:закупку|запрос\s+цен)\s+признать\s+несостоявш\w*"
    r"|(?:отменить|аннулировать)\s+(?:итоги|решение|протокол)"
    r"|(?:итоги|решение|протокол)[^.;:\n]{0,80}\s+(?:отмен[её]н\w*|аннулирован\w*)",
    re.I,
)
SIGNED = re.compile(
    r"^дата\s+подписания\s+протокола\s*:\s*(\d{2})\.(\d{2})\.(\d{4})\b",
    re.I | re.M,
)
WINNER_SECTION_END = re.compile(r"\bна\s+право\s+заключения\b|^\s*\d+\.\s", re.I | re.M)


def extract_rad_protocol(text: str) -> TenderFacts | None:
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
    if not rad_single_lot(scope):
        return TenderFacts(outcome="uncertain")
    if not CONSTRUCTION.search(scope.casefold()):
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
        outcome="won", event_type=EVENT_TYPE, purchase_number=purchases[0]["number"], lot="1",
        event_date=event_date, date_evidence=signed[0] if signed else None,
        company_name=winner["name"], inn=winner["inn"],
        scope_evidence=scope,
        evidence=decisions[decision.start():winner.end()],
        identity_evidence=winner[0],
    )
