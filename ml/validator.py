"""Проверка доказательств в исходном протоколе ЕИС."""

import re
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
INN = re.compile(r"\bИНН(?:ЮЛ|ФЛ)?\s*(?:№|:)?\s*([0-9]{12}|[0-9]{10})(?!\d)", re.IGNORECASE)
QUOTED_COMPANY = re.compile(r'\b(ооо|пао|оао|зао|ао|ип)\s*[«"„“]([^»"“”]+)[»"“”]')
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря",
)
LOT_MENTION = re.compile(r"\bлот(?:а|у)?\s*(?:no\.?\s*)?(?=\d|[a-zа-я]+\s+\d)")
DECISION_DATE = re.compile(r"\b(?:протокол\w*|подведени[ея]\s+итогов|решени[ея])\b")


def company_is_named(company: str, quote: str) -> bool:
    label = company_name_key(company)
    quote = normalize_company(quote)
    names = {company_name_key(f"{form} {name}") for form, name in QUOTED_COMPANY.findall(quote)}
    if names:
        return names == {label}
    following = r"(?=\s*(?:$|[,.;:–—)]|\b(?:инн|регион|оквэд|признан\w*|выиграл\w*|и заключить)\b))"
    return re.search(rf"(?<!\w){re.escape(label)}{following}", quote) is not None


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
    if not company_is_named(facts.company_name, identity):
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


def validate_protocol(text: str, facts: TenderFacts) -> tuple[int, str | None]:
    """Возвращает ревизию и причину отказа, если доказательств недостаточно."""
    scope = facts.scope_evidence
    evidence = facts.evidence
    if not (scope and evidence and scope in text and evidence in text):
        return 1, "Цитата о закупке или решение отсутствует в исходном тексте"
    if not facts.purchase_number or not facts.lot:
        return 1, "Не определены номер закупки и лот"

    if not re.search(rf"(?<!\d){facts.purchase_number}(?!\d)", scope):
        return 1, "Цитата не подтверждает номер закупки"
    lot = re.escape(normalize_lot(facts.lot))
    lot_pattern = re.compile(rf"\bлот(?:а|у)?\s*(?:no\.?\s*)?{lot}(?![\w/-]|\.\w)")
    if not lot_pattern.search(normalize_lot(scope)):
        return 1, "Цитата не подтверждает номер лота"
    decision = normalize_lot(evidence)
    if LOT_MENTION.search(decision) and not lot_pattern.search(decision):
        return 1, "Цитата итогового решения ссылается на другой лот"

    versions = {int(value) for value in REVISION.findall(text)}
    revision = next(iter(versions), 1)
    if len(versions) > 1 or facts.revision not in (None, revision):
        return 1, "Ревизия не подтверждена однозначно в исходном документе"
    if facts.event_date:
        proof = facts.date_evidence or scope
        if proof not in text or not DECISION_DATE.search(normalize_text(proof)) or not date_is_named(facts.event_date, proof):
            return 1, "Цитата не подтверждает дату результата закупки"

    if facts.outcome == "cancelled":
        if revision == 1 or not CANCELLATION.search(decision) or NEGATED.search(decision):
            return 1, "Отмена итогов или её ревизия не подтверждены"
        if not re.search(r"итог|результат|решени|протокол|закупк", decision):
            return 1, "Цитата не связывает отмену с итогами закупки"
        return revision, None

    if not CONSTRUCTION.search(scope.casefold()):
        return 1, "Предмет закупки не подтверждён как строительные работы"
    if not WINNER.search(decision) or NEGATED.search(decision) or CANCELLATION.search(decision):
        return 1, "Цитата не подтверждает решение о победителе"
    if not facts.company_name or not company_is_named(facts.company_name, evidence):
        return 1, "Решение не подтверждает название указанного победителя"

    return revision, validate_identity(text, facts)
