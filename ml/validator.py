"""Проверка доказательств в исходном протоколе ЕИС."""

import re
from dataclasses import dataclass
from datetime import date

from ml.classifier import TenderFacts
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key, is_valid_inn, normalize_company, normalize_text

CONSTRUCTION = re.compile(r"строительств|строительно[\s-]*монтаж|капитальн\w+\s+ремонт|реконструкци")
WINNER = re.compile(r"призна(?:ть|н\w*)\s+победител|победителем\s+призна|победитель\s*[:–—]|\bвыиграл\w*\b")
CANCELLATION = re.compile(r"\b(?:отмен[её]н\w*|отменить|аннулирован\w*|аннулировать)\b")
NEGATED = re.compile(
    r"\bне\s+(?:(?:был\w*|решено|планируется)\s+)?"
    r"(?:отмен\w*|аннулирован\w*|призн\w*|выиграл\w*)"
    r"|\b(?:отмен\w*|аннулирован\w*)\s+не\b"
)
REVISION = re.compile(r"(?im)^\s*(?:редакция|версия|ревизия)\s*(?:№|:)?\s*([1-9][0-9]*)\s*$")
INN_NUMBER = r"(?P<inn>[0-9]{12}|[0-9]{10})(?!\d)"
INN_LABEL = r"\bИНН(?:ЮЛ|ФЛ)?\s*(?:№|:)?\s*"
INN = re.compile(INN_LABEL + INN_NUMBER, re.IGNORECASE)
QUOTED_COMPANY = re.compile(r'\b(ооо|пао|оао|зао|ао|ип)\s*[«"„“]([^»"“”]+)[»"“”]')
RAD_SUBJECT = re.compile(r"^способ\s+и\s+предмет\s+закупки\s*:", re.I | re.M)
RAD_PURCHASE = re.compile(r"\(далее\s+ЭТП\)\s*:\s*№\s*(?P<number>[0-9]{19}|[0-9]{11})(?!\d)", re.I)
RAD_COMPANY_AND_INN = re.compile(
    r'(?P<name>(?:ООО|ПАО|ОАО|ЗАО|АО|ИП)\s*[«"][^»"\n]+[»"])'
    r'\s*(?:\(\s*(?:(?P<full_name>(?:общество с ограниченной ответственностью|'
    r'(?:публичное |открытое |закрытое )?акционерное общество)'
    r'\s*[«"][^»"\n]+[»"])\s*,\s*)?|,\s*)'
    + INN_LABEL + INN_NUMBER,
    re.I,
)
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря",
)
LOT_MENTION = re.compile(r"\bлот(?:а|у)?\s*(?:no\.?\s*)?(?=\d|[a-zа-я]+\s+\d)")
UNNUMBERED_LOT = re.compile(r"\bпо\s+лоту\s*:\s*[«\"]", re.I)
OTHER_LOTS = re.compile(r"\bлот(?:ы|ам|ах|ов)\b")
DECISION_DATE = re.compile(r"\b(?:протокол\w*|подведени[ея]\s+итогов|решени[ея])\b")
RESULT_REFERENCE = re.compile(r"\b(?:итог|результат|решени|протокол|закупк)\w*")
PURCHASE_REFERENCE = re.compile(
    r"\b(?:закупк\w*|извещени\w*)\s*(?:в\s+)?(?:еис\s*)?(?:no\.?\s*)?([0-9]{19}|[0-9]{11})(?!\d)"
)
LOT_REFERENCE = re.compile(
    r"\bлот(?:а|у|е|ом)?\s*(?:no\.?\s*(\w+(?:[./-]\w+)*)|(\d\w*(?:[./-]\w+)*))"
)
DECISION_BREAK = re.compile(r"(?<=[.!?;])\s+|\n[ \t]*\n")
CONDITIONAL_CANCELLATION = re.compile(r"\b(?:если|в случае|предлага\w*|планиру\w*)\b")


@dataclass(frozen=True)
class ProtocolValidation:
    revision: int = 1
    error: str | None = None
    cancellation: str | None = None


def company_is_named(company: str, quote: str) -> bool:
    label = company_name_key(company)
    quote = normalize_company(quote)
    names = {company_name_key(f"{form} {name}") for form, name in QUOTED_COMPANY.findall(quote)}
    if names:
        return names == {label}
    following = r"(?=\s*(?:$|[,.;:–—)]|\b(?:инн|регион|оквэд|признан\w*|выиграл\w*|и заключить)\b))"
    return re.search(rf"(?<!\w){re.escape(label)}{following}", quote) is not None


def winner_registry_name(facts: TenderFacts) -> str:
    identity = RAD_COMPANY_AND_INN.fullmatch(facts.identity_evidence or "")
    if identity and identity["full_name"] and company_is_named(facts.company_name, identity["name"]):
        return identity["full_name"]
    return facts.company_name


def date_is_named(value: date, quote: str) -> bool:
    iso = re.escape(value.isoformat())
    numeric = rf"0?{value.day}\.0?{value.month}\.{value.year}"
    written = rf'[«"]?0?{value.day}[»"]?\s+{MONTHS[value.month - 1]}\s+{value.year}'
    return re.search(rf"(?<!\d)(?:{iso}|{numeric}|{written})(?!\d)", normalize_text(quote)) is not None


def validate_identity(text: str, facts: TenderFacts) -> str | None:
    identity = facts.identity_evidence
    if not (facts.inn or facts.company_region or facts.company_okved):
        return "Для сверки победителя нужны ИНН или подтверждённые регион/ОКВЭД"
    if not identity or identity not in text:
        return "В исходном тексте нет точной цитаты с реквизитами победителя"
    rad_identity = RAD_COMPANY_AND_INN.fullmatch(identity)
    same_rad_company = rad_identity and company_name_key(rad_identity["name"]) == company_name_key(facts.company_name)
    if not same_rad_company and not company_is_named(facts.company_name, identity):
        return "Цитата об ИНН или других реквизитах относится к другой компании"

    inns = set(INN.findall(identity))
    if facts.inn:
        if not is_valid_inn(facts.inn):
            return "ИНН победителя не прошёл проверку контрольных цифр"
        if inns != {facts.inn}:
            return "ИНН в исходном тексте не привязан однозначно к победителю"
    elif inns:
        return "ИНН есть в цитате о победителе, но отсутствует в ответе модели"

    quote = normalize_text(identity)
    if facts.company_region:
        region = re.escape(normalize_text(facts.company_region))
        if not re.search(rf"\bрегион(?:а|\s+регистрации)?\s*[:–—-]?\s*{region}(?![\w-])", quote):
            return "Цитата не подтверждает регион регистрации победителя"
    if facts.company_okved:
        okved = re.escape(facts.company_okved)
        if not re.search(rf"\bоквэд\s*[:№]?\s*{okved}(?![0-9]|\.[0-9])", quote):
            return "Цитата не подтверждает ОКВЭД победителя"
    return None


def rad_single_lot(scope: str) -> bool:
    normalized = normalize_lot(scope)
    return (
        RAD_SUBJECT.match(scope) is not None
        and RAD_PURCHASE.search(scope) is not None
        and len(UNNUMBERED_LOT.findall(scope)) == 1
        and not LOT_MENTION.search(normalized)
        and not OTHER_LOTS.search(normalized)
    )


def _is_cancellation(decision: str) -> bool:
    return bool(
        CANCELLATION.search(decision) and RESULT_REFERENCE.search(decision)
        and not NEGATED.search(decision) and not CONDITIONAL_CANCELLATION.search(decision)
    )


def _revisions(text: str) -> set[int]:
    return {int(value) for value in REVISION.findall(text)}


def _lot_references(text: str) -> set[str]:
    return {marked or number for marked, number in LOT_REFERENCE.findall(text)}


def _later_decisions(before: str, tail: str, purchase: str, lot: str) -> tuple[str | None, set[int], bool]:
    """Сохраняет область последнего решения и ревизии в этой области."""
    purchases, lots = {purchase}, {lot}
    earlier = normalize_lot(before)
    purchase_is_unambiguous = not (set(PURCHASE_REFERENCE.findall(earlier)) - {purchase})
    lot_is_unambiguous = not (_lot_references(earlier) - {lot})
    revisions: set[int] = set()
    cancellation = None
    cancellation_revisions: set[int] = set()
    saw_cancellation = False
    allow_revision_footer = False
    for fragment in DECISION_BREAK.split(tail):
        if not fragment.strip():
            continue
        if allow_revision_footer and (footer := REVISION.fullmatch(fragment.strip())):
            cancellation_revisions.add(int(footer[1]))
        allow_revision_footer = False
        decision = normalize_lot(fragment)
        purchase_refs = set(PURCHASE_REFERENCE.findall(decision))
        lot_refs = _lot_references(decision)
        if purchase_refs and purchase_refs != purchases:
            purchases, lots, revisions = purchase_refs, set(), set()
        if purchase_refs:
            purchase_is_unambiguous = True
        if lot_refs and lot_refs != lots:
            lots, revisions = lot_refs, set()
        if lot_refs:
            lot_is_unambiguous = True
        revisions.update(_revisions(fragment))

        if not CANCELLATION.search(decision) or not RESULT_REFERENCE.search(decision):
            continue
        saw_cancellation = True
        if not _is_cancellation(decision) or purchase not in purchases or lot not in lots:
            continue
        # Убираем отдельную строку ревизии только перед цитатой решения.
        if header := REVISION.match(fragment):
            fragment = fragment[header.end():]
        cancellation = fragment.strip()
        if (
            purchases == {purchase} and lots == {lot}
            and purchase_is_unambiguous and lot_is_unambiguous and not OTHER_LOTS.search(decision)
        ):
            cancellation_revisions = revisions.copy()
            allow_revision_footer = True
        else:
            cancellation_revisions = set()
    return cancellation, cancellation_revisions, saw_cancellation


def validate_protocol(text: str, facts: TenderFacts) -> ProtocolValidation:
    """Проверяет исходное решение и его отмену в следующей части протокола."""
    scope = facts.scope_evidence
    evidence = facts.evidence
    if not (scope and evidence and scope in text and evidence in text):
        return ProtocolValidation(error="Цитата о закупке или решение отсутствует в исходном тексте")
    if not facts.purchase_number or not facts.lot:
        return ProtocolValidation(error="Не определены номер закупки и лот")

    if not re.search(rf"(?<!\d){facts.purchase_number}(?!\d)", scope):
        return ProtocolValidation(error="Цитата не подтверждает номер закупки")
    lot = normalize_lot(facts.lot)
    lot_pattern = re.compile(rf"\bлот(?:а|у|е|ом)?\s*(?:no\.?\s*)?{re.escape(lot)}(?![\w/-]|\.\w)")
    numbered_lot = lot_pattern.search(normalize_lot(scope))
    if not numbered_lot and not (lot == "1" and rad_single_lot(scope)):
        return ProtocolValidation(error="Цитата не подтверждает номер лота")
    decision = normalize_lot(evidence)
    decision_purchases = set(PURCHASE_REFERENCE.findall(decision))
    if decision_purchases and decision_purchases != {facts.purchase_number}:
        return ProtocolValidation(error="Цитата итогового решения ссылается на другую закупку")
    decision_lots = _lot_references(decision)
    if (decision_lots and decision_lots != {lot}) or (LOT_MENTION.search(decision) and not lot_pattern.search(decision)):
        return ProtocolValidation(error="Цитата итогового решения ссылается на другой лот")

    if facts.event_date:
        proof = facts.date_evidence or scope
        if proof not in text or not DECISION_DATE.search(normalize_text(proof)) or not date_is_named(facts.event_date, proof):
            return ProtocolValidation(error="Цитата не подтверждает дату результата закупки")

    if facts.outcome == "cancelled":
        # An unqualified quotation in a multi-lot or multi-purchase protocol cannot
        # identify the event to retract simply by borrowing scope from another section.
        context = normalize_lot(text)
        if not decision_lots and _lot_references(context) - {lot}:
            return ProtocolValidation(error="Цитата об отмене не определяет лот однозначно")
        if not decision_purchases and set(PURCHASE_REFERENCE.findall(context)) - {facts.purchase_number}:
            return ProtocolValidation(error="Цитата об отмене не определяет закупку однозначно")
        versions = _revisions(text)
        revision = next(iter(versions), 1)
        if len(versions) != 1 or revision == 1 or facts.revision not in (None, revision) or not _is_cancellation(decision):
            return ProtocolValidation(error="Отмена итогов или её ревизия не подтверждены")
        return ProtocolValidation(revision=revision, cancellation=evidence)

    if not CONSTRUCTION.search(scope.casefold()):
        return ProtocolValidation(error="Предмет закупки не подтверждён как строительные работы")
    if not WINNER.search(decision) or NEGATED.search(decision) or CANCELLATION.search(decision):
        return ProtocolValidation(error="Цитата не подтверждает решение о победителе")
    rad_identity = facts.identity_evidence and RAD_COMPANY_AND_INN.fullmatch(facts.identity_evidence)
    if rad_identity and evidence.endswith(facts.identity_evidence):
        prefix = evidence[:-len(facts.identity_evidence)]
        named = (
            company_is_named(facts.company_name, rad_identity["name"])
            and not QUOTED_COMPANY.search(normalize_company(prefix))
        )
    else:
        named = bool(facts.company_name) and company_is_named(facts.company_name, evidence)
    if not named:
        return ProtocolValidation(error="Решение не подтверждает название указанного победителя")

    evidence_end = text.index(evidence) + len(evidence)
    before, tail = text[:evidence_end], text[evidence_end:]
    cancellation, later_versions, saw_cancellation = _later_decisions(before, tail, facts.purchase_number, lot)
    prior_versions = _revisions(before if saw_cancellation else text)
    revision = next(iter(prior_versions), 1)
    if cancellation:
        later_revision = next(iter(later_versions), 1)
        if len(prior_versions) > 1 or len(later_versions) != 1 or later_revision <= revision:
            return ProtocolValidation(error="Победа противоречит позднейшей отмене итогов, более высокая ревизия не подтверждена")
        return ProtocolValidation(revision=later_revision, cancellation=cancellation)
    if len(prior_versions) > 1 or facts.revision not in (None, revision):
        return ProtocolValidation(error="Ревизия не подтверждена однозначно в исходном документе")

    return ProtocolValidation(revision=revision, error=validate_identity(text, facts))
