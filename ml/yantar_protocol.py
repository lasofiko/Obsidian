"""Extract final tender decisions from numbered Rosseti Yantar PDF protocols."""

import re
from datetime import date

from ml.classifier import EVENT_TYPE, TenderFacts
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key
from ml.rad_protocol import CONFLICT, DRAFT_TITLE
from ml.validator import (
    INN, INN_LABEL, INN_NUMBER, OTHER_LOTS, POSTAL_ADDRESS, SCORED_PROPOSAL,
    UNRELATED_ADDRESS, _lot_references, confirms_construction_works,
)

HEADER = re.compile(
    r"(?im)^[ \t]*протокол[ \t]+подведения[ \t]+итогов[ \t]+процедуры[ \t]+№[ \t]*"
    r"(?P<purchase>[0-9]{19}|[0-9]{11})(?!\d)[ \t]+от[ \t]+"
    r"(?P<day>[0-9]{2})\.(?P<month>[0-9]{2})\.(?P<year>[0-9]{4})(?!\d)",
)
SUBJECT = re.compile(r"(?im)^[ \t]*[0-9]+\.[ \t]+наименование\s+процедуры\s+и\s+предмет\s+договора\s+лота\s*:")
ITEM = re.compile(r"(?m)^[ \t]*[0-9]+\.[ \t]+")
AWARD = re.compile(
    r"(?im)^[ \t]*[0-9]+\.[ \t]+в\s+результате\s+подведения\s+итогов\s+признать\s+победителем\b",
)
NAME = (
    r"(?:ООО|АО|ПАО|ЗАО|ОАО|ИП|общество\s+с\s+ограниченной\s+ответственностью"
    r"|(?:(?:публичное|открытое|закрытое)\s+)?акционерное\s+общество)"
    r'\s*(?:«[^»]{1,180}»|"[^"]{1,180}"|„[^“]{1,180}“)'
)
AWARDED_COMPANY = re.compile(rf"(?P<name>{NAME})\s+и\s+заключить\s+договор\b", re.I)
PARTICIPANT = re.compile(rf"(?im)^[ \t]*(?P<bid>[0-9]{{1,18}})[ \t]*\r?\n[ \t]*(?P<name>{NAME})")
PARTICIPANT_INN = re.compile(r"\s*,\s*" + INN_LABEL + INN_NUMBER, re.I)


def extract_yantar_protocol(text: str) -> TenderFacts | None:
    headers = list(HEADER.finditer(text))
    if not headers or headers[0].start() > 200:
        return None
    header = headers[0]
    subject = SUBJECT.search(text, header.end())
    decisions = list(AWARD.finditer(text))
    if not subject:
        return None
    if (DRAFT_TITLE.search(text[:subject.start()]) or CONFLICT.search(text)
            or any(item.groupdict() != header.groupdict() for item in headers[1:]) or len(decisions) > 1):
        return TenderFacts(outcome="uncertain")
    if not decisions:
        return None
    decision = decisions[0]
    scope_end = ITEM.search(text, subject.end(), decision.start())
    if not scope_end:
        return None
    scope = text[header.start():scope_end.start()].strip()
    if not confirms_construction_works(text[subject.end():scope_end.start()]):
        return TenderFacts(outcome="irrelevant")
    lots = _lot_references(normalize_lot(scope))
    tail = ITEM.search(text, decision.end())
    decision_end = tail.start() if tail else len(text)
    if (len(lots) != 1 or _lot_references(normalize_lot(text[decision.start():decision_end])) != lots
            or OTHER_LOTS.search(normalize_lot(text))):
        return TenderFacts(outcome="uncertain")
    score = SCORED_PROPOSAL.match(text, decision.end(), decision_end)
    award = AWARDED_COMPANY.match(text, score.end(), decision_end) if score else None
    if not award:
        return TenderFacts(outcome="uncertain")

    name = award["name"]
    winner = company_name_key(name)
    rows = list(PARTICIPANT.finditer(text, scope_end.end(), decision.start()))
    winner_rows = [row for row in rows if company_name_key(row["name"]) == winner]
    bids = {row["bid"] for row in winner_rows}
    if len(bids) != 1 or any(row["bid"] in bids and row not in winner_rows for row in rows):
        return TenderFacts(outcome="uncertain")

    identities: dict[str, str] = {}
    for row, following in zip(rows, [*rows[1:], decision], strict=True):
        if row not in winner_rows:
            continue
        next_item = ITEM.search(text, row.end(), following.start())
        row_end = next_item.start() if next_item else following.start()
        address = POSTAL_ADDRESS.match(text, row.end(), row_end)
        if not address or UNRELATED_ADDRESS.search(address[0]):
            return TenderFacts(outcome="uncertain")
        inn = PARTICIPANT_INN.match(text, address.end(), row_end)
        if not inn or set(INN.findall(text, address.end(), row_end)) != {inn["inn"]}:
            return TenderFacts(outcome="uncertain")
        identities.setdefault(inn["inn"], text[row.start("name"):inn.end()])
    if len(identities) != 1:
        return TenderFacts(outcome="uncertain")

    try:
        event_date = date(int(header["year"]), int(header["month"]), int(header["day"]))
    except ValueError:
        return TenderFacts(outcome="uncertain")
    inn, identity = next(iter(identities.items()))
    return TenderFacts(
        outcome="won", event_type=EVENT_TYPE, purchase_number=header["purchase"], lot=next(iter(lots)),
        event_date=event_date, date_evidence=header[0], company_name=name, inn=inn,
        scope_evidence=scope, evidence=text[decision.start():award.end()], identity_evidence=identity,
    )
