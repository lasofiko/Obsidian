"""Проверка доказательств в исходном протоколе ЕИС."""

import re
from dataclasses import dataclass
from datetime import date

from ml.classifier import TenderFacts
from ml.deduplicator import normalize_lot
from ml.entity_resolver import company_name_key, is_valid_inn, normalize_company, normalize_text

CONSTRUCTION = re.compile(
    r"\b(?:строительств\w*|строительн\w*\s+работ\w*|строительно[\s-]*монтаж\w*|"
    r"капитальн\w*\s+ремонт\w*|реконструкци\w*)\b"
)
NON_WORK_SUBJECT = re.compile(
    r"\b(?:поставк\w*|поставить|аренд\w*|проектировани\w*|"
    r"(?:разработк\w*|подготовк\w*)\s+(?:проектн\w*|проектно-сметн\w*|рабоч\w*)\s+документаци\w*|"
    r"строительн\w*\s+контрол\w*|авторск\w*\s+надзор\w*)\b"
)
WINNER_SCOPE = r"(?:по\s+)?(?:лот\w*|закупк\w*|аукцион\w*|конкурс\w*|торг\w*)(?:\s+no\.?\s*\d[\w./-]*)?"
WINNER = re.compile(
    r"\bпризна(?:ть|л\w*|н\w*)\s+победител\w*"
    rf"|\bпобедителем(?:\s+{WINNER_SCOPE})?\s+призна\w*"
    rf"|\bпобедитель(?:\s+{WINNER_SCOPE})?\s*[:–—]|\bвыиграл\w*\b"
)
CANCELLATION = re.compile(r"\b(?:отмен[её]н\w*|отменить|отменил\w*|аннулирован\w*|аннулировать|аннулировал\w*)\b")
CANCELLATION_EFFECT = r"\b(?:отмен[её]н|аннулирован|отменил|аннулировал)[аоиы]?\b"
CANCELLATION_AUTHORITY = re.compile(
    r"\b(?:(?:реш(?:ено|ил[аи]?)|постанов(?:лено|ил[аи]?)|приня(?:то|л[аи]?)\s+решение)\s*[:–—-]?"
    r"|решение\s+(?:(?:закупочной\s+)?комиссии|заказчика|суда|фас)\s*:)\s*$"
)
RESULT_OBJECT = (
    r"\b(?:итоги|результаты|итоговый\s+протокол|протокол\s+подведения\s+итогов"
    r"|решение\s+(?:о\s+(?:победителе|результатах|подведении\s+итогов|признании\s+победител\w*|выборе\s+победителя)"
    r"|об\s+определении\s+победителя))"
    r"(?:\s+(?:(?:по|в)\s+)?(?:закупк[иеу]|лот[ауе]?|аукциона|конкурса|торгов|запроса\s+цен)"
    r"(?:\s+(?:no\.?\s*)?\d[\w./-]*)?){0,3}"
)
CANCELLED_RESULT = re.compile(
    rf"{RESULT_OBJECT}\s+(?:был[аои]?\s+)?{CANCELLATION_EFFECT}"
    rf"|(?:{CANCELLATION_EFFECT}|(?P<order>\b(?:отменить|аннулировать)\b))\s+{RESULT_OBJECT}"
    r"(?=\s*(?:$|[,;:.!?)]|(?:и|а|но)\b))"
)
NEGATED = re.compile(
    r"\bне\s+(?:(?:был\w*|решено|планируется)\s+)?"
    r"(?:отмен\w*|аннулирован\w*|призн\w*|выиграл\w*)"
    r"|\b(?:отмен\w*|аннулирован\w*)\s+не\b"
)
REVISION = re.compile(r"(?im)^\s*(?:редакция|версия|ревизия)\s*(?:№|:)?\s*([1-9][0-9]*)\s*$")
INN_NUMBER = r"(?P<inn>[0-9]{12}|[0-9]{10})(?!\d)"
INN_LABEL = r"\bИНН(?:ЮЛ|ФЛ)?(?:\s*/\s*КПП)?\s*(?:№|:)?\s*"
INN = re.compile(INN_LABEL + INN_NUMBER, re.IGNORECASE)
QUOTED_COMPANY = re.compile(r'\b(ооо|пао|оао|зао|ао|ип)\s*[«"„“]([^»"“”]+)[»"“”]')
RAD_SUBJECT = re.compile(r"^способ\s+и\s+предмет\s+закупки\s*:", re.I | re.M)
RAD_PURCHASE = re.compile(r"\(далее\s+ЭТП\)\s*:\s*№\s*(?P<number>[0-9]{19}|[0-9]{11})(?!\d)", re.I)
RAD_COMPANY_AND_INN = re.compile(
    r'(?P<name>(?:ООО|ПАО|ОАО|ЗАО|АО|ИП)\s*[«"][^»"\n]+[»"])'
    r'\s*(?:\(\s*(?:(?P<full_name>(?:общество с ограниченной ответственностью|'
    r'(?:публичное |открытое |закрытое )?акционерное общество)'
    r'\s*[«"][^»"\n]+[»"])\s*,\s*)?|,\s*|(?=ИНН\s*/\s*КПП))'
    + INN_LABEL + INN_NUMBER + r"(?:\s*/\s*[0-9]{9}(?![0-9])|(?!\s*/))",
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
DECISION_REQUEST = re.compile(
    r"\b(?:прос(?:ит\w*|ят|ил\w*|ьб\w*|им)|прошу|попрос\w*|ходатайств\w*|требовани\w*|требу\w*|рекоменд\w*)\b"
)
NON_FINAL_WINNER = re.compile(
    r"\b(?:отказ\w*|предлож\w*|отклон\w*|рассмотр\w*\s+(?:возможность|вопрос)|"
    r"проект\s+(?:(?:итогов\w*|закупочн\w*)\s+)?(?:решени\w*|протокол\w*)|черновик\w*)\b"
)
NON_FINAL_WINNER_HEADING = re.compile(
    r"(?im)^\s*(?:проект\s+(?:(?:итогов\w*|закупочн\w*)\s+)?(?:решени\w*|протокол\w*)|черновик\w*)"
    r"[^\n.!?;]*[.:]?\s*(?:\d+[.)]\s*)?\Z"
)
WINNER_AUTHORITY = re.compile(
    r"\b(?:(?:комиссия|заказчик|организатор)\s+(?:единогласно\s+)?"
    r"(?:решил[аи]?|постановил[аи]?|принял[аи]?\s+решение)|решено|постановлено|принято\s+решение|"
    r"решение\s+(?:закупочной\s+)?комиссии|по\s+результатам\s+ранжировки\s+заявок)"
    r"\s*[:–—-]?\s*(?:\d+[.)]\s*)?$"
)
CANCELLATION_CLAUSE_BREAK = re.compile(r"[,;](?!\s*(?:что|чтобы)\b)\s*")
UNQUOTED_WINNER = re.compile(
    r"\b(?:ооо|пао|оао|зао|ао|ип)\s+\w[\w-]*"
    r"(?:\s+(?!(?:в|по|на|с|за|и|инн|кпп|призна\w*|выиграл\w*)\b)\w[\w-]*)*"
)
WINNER_INN = re.compile(r"\s*[,(:–—-]?\s*" + INN_LABEL + INN_NUMBER, re.I)


@dataclass(frozen=True)
class ProtocolValidation:
    revision: int = 1
    error: str | None = None
    cancellation: str | None = None


@dataclass(frozen=True)
class CancellationTarget:
    """Published decision resolved by the caller independently of the raw document."""

    purchase_number: str
    lot: str
    protocol_number: str
    published_revision: int
    cancellation_revision: int


TARGET_PROTOCOL = re.compile(
    r"\b(?:итогов\w*\s+протокол\w*|протокол\w*\s+подведения\s+итогов)"
    r"\s+no\.?\s*([\w/-]+(?:\.[\w/-]+)*)"
)
CANCELLATION_SCOPE = (
    r"(?:итоговый\s+протокол|протокол\s+подведения\s+итогов)\s+no\.?\s*[\w/-]+(?:\.[\w/-]+)*"
    r"\s+закупки\s+(?:no\.?\s*)?\d+\s+по\s+лоту\s+(?:no\.?\s*)?[\w/-]+(?:\.[\w/-]+)*"
)
FINAL_CANCELLATION = re.compile(
    r"(?:"
    r"(?:(?:закупочная\s+)?комиссия\s+(?:решила|постановила|приняла решение)"
    r"|решено|постановлено|принято решение|решение\s+(?:закупочной\s+)?комиссии:)"
    rf"\s*(?:[:–—]\s*)?(?:отменить|аннулировать)\s+{CANCELLATION_SCOPE}"
    rf"|{CANCELLATION_SCOPE}\s+(?:был\s+)?(?:отмен[её]н|аннулирован)"
    rf"|(?:закупочная\s+)?комиссия\s+(?:отменила|аннулировала)\s+{CANCELLATION_SCOPE}"
    r")(?:(?:,?\s+и\s+|,\s+)(?:(?:поручить|просить)\s+)?уведомить\s+участников)?"
    r"[.!]?"
)


def confirms_construction_works(scope: str) -> bool:
    subject = normalize_text(scope)
    return bool(CONSTRUCTION.search(subject) and not NON_WORK_SUBJECT.search(subject))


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


def _is_cancellation(decision: str, *, evidence: str | None = None) -> bool:
    if NEGATED.search(decision) or CONDITIONAL_CANCELLATION.search(decision):
        return False
    for match in CANCELLED_RESULT.finditer(decision):
        if evidence is not None and match[0] not in evidence:
            continue
        before = CANCELLATION_CLAUSE_BREAK.split(decision[:match.start()])[-1]
        if not DECISION_REQUEST.search(before) and (not match["order"] or CANCELLATION_AUTHORITY.search(before)):
            return True
    return False


def _decision_context(text: str, evidence: str) -> str:
    start = text.index(evidence)
    end = start + len(evidence)
    before = list(DECISION_BREAK.finditer(text, 0, start))
    after = DECISION_BREAK.search(text, end)
    left = before[-1].end() if before else 0
    right = after.start() if after else len(text)
    return normalize_lot(text[left:right])


def _revisions(text: str) -> set[int]:
    return {int(value) for value in REVISION.findall(text)}


def _lot_references(text: str) -> set[str]:
    return {marked or number for marked, number in LOT_REFERENCE.findall(text)}


def validate_separate_cancellation(text: str, target: CancellationTarget) -> ProtocolValidation:
    if not 1 <= target.published_revision < target.cancellation_revision:
        return ProtocolValidation(error="Не подтверждена более высокая ревизия отмены")
    normal = normalize_lot(text)
    purchase = {target.purchase_number}
    lot = {normalize_lot(target.lot)}
    protocol = {normalize_lot(target.protocol_number)}
    if (set(PURCHASE_REFERENCE.findall(normal)) != purchase or _lot_references(normal) != lot
            or set(TARGET_PROTOCOL.findall(normal)) != protocol or OTHER_LOTS.search(normal)):
        return ProtocolValidation(error="Отмена не указывает однозначно на опубликованный протокол закупки и лота")

    evidence = []
    for fragment in DECISION_BREAK.split(text):
        clause = normalize_lot(fragment)
        if (len(TARGET_PROTOCOL.findall(clause)) != 1 or set(PURCHASE_REFERENCE.findall(clause)) != purchase
                or _lot_references(clause) != lot):
            continue
        # A request or draft may quote an operative clause without making it a decision.
        if FINAL_CANCELLATION.fullmatch(clause) and not NON_FINAL_WINNER_HEADING.search(text[:text.index(fragment)]):
            evidence.append(fragment.strip())
    if len(evidence) != 1:
        return ProtocolValidation(error="Нет однозначной дословной цитаты об отмене опубликованного решения")
    return ProtocolValidation(revision=target.cancellation_revision, cancellation=evidence[0])


def _non_final_winner_context(decision: str, marker: re.Match) -> bool:
    prefix = QUOTED_COMPANY.sub("", decision[:marker.start()])
    return bool(DECISION_REQUEST.search(prefix) or NON_FINAL_WINNER.search(prefix))


def _named_winners(decision: str) -> set[tuple[str, str | None]]:
    decision = normalize_company(decision)
    markers = list(WINNER.finditer(decision))
    if not markers:
        return set()
    companies = sorted(
        [*QUOTED_COMPANY.finditer(decision), *UNQUOTED_WINNER.finditer(decision)], key=lambda m: m.start(),
    )
    names = set()
    for index, marker in enumerate(markers):
        if _non_final_winner_context(decision, marker):
            continue
        previous = next((company for company in reversed(companies) if company.end() <= marker.start()), None)
        if (
            previous and marker[0].startswith(("признан", "выиграл"))
            and not decision[previous.end():marker.start()].strip(" ,")
        ):
            winner = previous
        else:
            end = markers[index + 1].start() if index + 1 < len(markers) else len(decision)
            winner = next((company for company in companies if marker.end() <= company.start() < end), None)
        if winner:
            inn = WINNER_INN.match(decision, winner.end())
            names.add((company_name_key(winner[0]), inn["inn"] if inn else None))
    return names


def _has_conflicting_winner(text: str, facts: TenderFacts, lot: str) -> bool:
    expected = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    purchases, lots = {facts.purchase_number}, {lot}
    for fragment in DECISION_BREAK.split(text):
        decision = normalize_lot(fragment)
        purchase_refs = set(PURCHASE_REFERENCE.findall(decision))
        if purchase_refs and purchase_refs != purchases:
            purchases, lots = purchase_refs, set()
        if lot_refs := _lot_references(decision):
            lots = lot_refs
        if purchases != {facts.purchase_number} or lots != {lot} or OTHER_LOTS.search(decision):
            continue
        if NEGATED.search(decision) or CONDITIONAL_CANCELLATION.search(decision):
            continue
        if any(name not in expected or (facts.inn and inn and inn != facts.inn)
               for name, inn in _named_winners(decision)):
            return True
    return False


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


def validate_protocol(text: str, facts: TenderFacts, *, source_lot: str | None = None) -> ProtocolValidation:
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
    if not numbered_lot and source_lot != lot and not (lot == "1" and rad_single_lot(scope)):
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
        if (
            len(versions) != 1 or revision == 1 or facts.revision not in (None, revision)
            or not _is_cancellation(_decision_context(text, evidence), evidence=decision)
        ):
            return ProtocolValidation(error="Отмена итогов или её ревизия не подтверждены")
        return ProtocolValidation(revision=revision, cancellation=evidence)

    if not confirms_construction_works(scope):
        return ProtocolValidation(error="Предмет закупки не подтверждён как строительные работы")
    if not WINNER.search(decision) or NEGATED.search(decision) or CANCELLATION.search(decision):
        return ProtocolValidation(error="Цитата не подтверждает решение о победителе")
    context = _decision_context(text, evidence)
    evidence_offset = context.find(decision)
    marker = WINNER.search(context, evidence_offset) if evidence_offset >= 0 else None
    raw_prefix = text[:text.index(evidence)]
    if (not marker or NEGATED.search(context) or _non_final_winner_context(context, marker)
            or CONDITIONAL_CANCELLATION.search(context) or NON_FINAL_WINNER_HEADING.search(raw_prefix)):
        return ProtocolValidation(error="В контексте цитаты победа не подтверждена решением комиссии")
    # A model can quote the decision while omitting the preceding lot heading.
    preceding = normalize_lot(raw_prefix)
    nearby_lots = _lot_references(context)
    lot_refs = LOT_REFERENCE.findall(preceding)
    if not nearby_lots and lot_refs:
        marked, number = lot_refs[-1]
        nearby_lots = {marked or number}
    if nearby_lots and nearby_lots != {lot}:
        return ProtocolValidation(error="Контекст решения указывает на другой лот")
    nearby_purchases = set(PURCHASE_REFERENCE.findall(context))
    if not nearby_purchases:
        nearby_purchases = set(PURCHASE_REFERENCE.findall(preceding)[-1:])
    if nearby_purchases and nearby_purchases != {facts.purchase_number}:
        return ProtocolValidation(error="Контекст решения указывает на другую закупку")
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
    if _has_conflicting_winner(text, facts, lot):
        return ProtocolValidation(error="В протоколе указаны разные победители одной закупки и лота")
    if marker[0].startswith("признать") and not (
        WINNER_AUTHORITY.search(context[:marker.start()]) or WINNER_AUTHORITY.search(preceding)
    ):
        return ProtocolValidation(error="Формулировка о победителе не входит в подтверждённое итоговое решение")
    if len(prior_versions) > 1 or facts.revision not in (None, revision):
        return ProtocolValidation(error="Ревизия не подтверждена однозначно в исходном документе")

    return ProtocolValidation(revision=revision, error=validate_identity(text, facts))
