"""Проверка доказательств в исходном протоколе ЕИС."""

import re
from collections.abc import Iterator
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
WINNER_SCOPE = (
    r"(?:по\s+)?(?:лот\w*|закупк\w*|аукцион\w*|конкурс\w*|торг\w*|запрос\w*\s+цен)"
    r"(?:\s+(?:no\.?\s*)?\d\w*(?:[./-]\w+)*)?"
)
WINNER = re.compile(
    rf"\bпризна(?:ть|л\w*|н\w*)\s+победител\w*(?:\s+{WINNER_SCOPE})?"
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
INN_LABEL = r"\bИНН(?:ЮЛ|ФЛ)?(?:\s*/\s*КПП)?\s*(?:№|no\.?|:)?\s*"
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
    r"\bлот(?:а|у|е|ом)?\s*(?:no\.?\s*([a-zа-яё]+\s+\d\w*(?:[./-]\w+)+|\w+(?:[./-]\w+)*)"
    r"|(\d\w*(?:[./-]\w+)*))"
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
    r"решение\s+(?:закупочной\s+)?комиссии|по\s+результатам\s+ранжировки\s+заявок"
    r"|в\s+результате\s+подведения\s+итогов)"
    r"\s*[:–—-]?\s*(?:\d+[.)]\s*)?$"
)
CANCELLATION_CLAUSE_BREAK = re.compile(r"[,;](?!\s*(?:что|чтобы)\b)\s*")
UNQUOTED_WINNER = re.compile(
    r"\b(?:ооо|пао|оао|зао|ао|ип)\s+\w[\w-]*"
    r"(?:\s+(?!(?:в|по|на|с|за|и|инн|кпп|призна\w*|выиграл\w*)\b)\w[\w-]*)*"
)
WINNER_INN = re.compile(r"\s*[,(:–—-]?\s*" + INN_LABEL + INN_NUMBER, re.I)
WINNER_INN_WITH_REGISTERED_NAME = re.compile(
    r'\s*\(\s*(?:ооо|пао|оао|зао|ао)\s*[«"][^»"]+[»"]\s*,\s*' + INN_LABEL + INN_NUMBER,
    re.I,
)
PARTICIPANT_INN = re.compile(r"\s*[,|():–—-]*\s*" + INN_LABEL + INN_NUMBER, re.I)
SCORED_PROPOSAL = re.compile(
    r"/\s*наилучшим\s+предложение\s+участника\s+запроса\s+предложений\b"
    r"(?:[^;.!?]|\.(?!\s)){0,950}?,"
    r"\s*набравш\w+\s+наибольшее\s+количество\s+баллов\s*"
    r"\([0-9]+(?:[.,][0-9]+)?\s+балл(?:а|ов)?\)\s*[-–—]\s*",
    re.I,
)
POSTAL_ADDRESS = re.compile(
    r"\s*,\s*[0-9]{6}(?:\s*,\s*(?:респ(?:ублика)?|обл(?:асть)?|край|г(?:ород)?|м(?:естечко)?|"
    r"ул(?:ица)?|пер(?:еулок)?|просп(?:ект)?|дом|д|к(?:орпус)?|стр(?:оение)?|пом(?:ещение)?|"
    r"оф(?:ис)?|кв(?:артира)?)\.?\s+[\w./№-]+(?:\s+[\w./№-]+){0,7}){1,8}"
    r"(?=\s*,\s*инн\b)",
    re.I,
)
UNRELATED_ADDRESS = re.compile(
    r"\b(?:заказчик\w*|организатор\w*|участник\w*|заявител\w*|поставщик\w*|инн|кпп|огрн)\b",
    re.I,
)
COMPANY_FIELDS = re.compile(
    r"\s*[,|():–—-]*\s*(?:"
    + INN_LABEL + INN_NUMBER + r"(?:\s*/\s*[0-9]{9}(?![0-9]))?"
    r"|\b(?:кпп|огрн(?:ип)?)\s*[:№]?\s*[0-9]+"
    r"|\bоквэд\s*[:№]?\s*(?P<okved>[0-9]{2}(?:\.[0-9]{1,2}){0,2})(?![0-9]|\.[0-9])"
    r"|\bрегион(?:а|\s+регистрации)?\s*[:–—-]?\s*(?P<region>[^,;()|!?]+?)"
    r")(?=\s*(?:$|[,;)|!?]|\.\s*$|\b(?:инн|оквэд|кпп|огрн)\b))",
    re.I,
)
CUSTOMER_ROLE = re.compile(
    r"^[ \t]*(?:\d+[.)][ \t]+)?(?:заказчик|(?:наименование|реквизиты)\s+заказчика|организатор\s+закупки)\b"
    r"(?:[ \t]*[:–—|-]|[ \t]+(?=ооо|пао|оао|зао|ао|ип\b)|[ \t]*(?:\r?\n|$))",
    re.I,
)
APPLICATION = r"(?:заявк(?:а|у|е|и|ой|ою)|(?:регистрационный\s+)?номер\s+заявки)"
BID_NUMBER = r"(?:no\.?\s*)?(?P<bid>[0-9][\w./-]*?)(?=\s|[,;:|)!?]|\.(?![\w/.-])|$)"
WINNING_BID = re.compile(rf"(?:участник\w*\s+(?:с\s+)?(?:{APPLICATION}\s+)?|{APPLICATION}\s+){BID_NUMBER}")
BID_ROW = re.compile(rf"(?:[0-9]+[.)]\s+)?{APPLICATION}\s+{BID_NUMBER}\s*[:|–—-]\s*")


@dataclass(frozen=True)
class ProtocolValidation:
    revision: int = 1
    error: str | None = None
    cancellation: str | None = None
    cancellation_start: int | None = None
    identity_start: int | None = None


@dataclass(frozen=True)
class CancellationTarget:
    """Final decision resolved by the caller independently of the cancellation."""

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
    return _company_mention(company, normalize_company(quote)) is not None


def _company_mention(company: str, quote: str) -> re.Match | None:
    label = company_name_key(company)
    names = list(QUOTED_COMPANY.finditer(quote))
    if names:
        return names[0] if {_mentioned_company_key(name) for name in names} == {label} else None
    following = r"(?=\s*(?:$|[,.;:|()–—]|\b(?:инн|регион|оквэд|признан\w*|выиграл\w*|и заключить)\b))"
    return re.search(rf"(?<!\w){re.escape(label)}{following}", quote)


def _mentioned_company_key(mention: re.Match) -> str:
    return company_name_key(" ".join(mention.groups()) if mention.re == QUOTED_COMPANY else mention[0])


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
    if not identity or not re.search(rf"(?<!\w){re.escape(identity)}(?!\w)", text):
        return "В исходном тексте нет точной цитаты с реквизитами победителя"
    quote = normalize_company(identity)
    rad_identity = RAD_COMPANY_AND_INN.match(identity)
    fields: dict[str, set[str]] = {"inn": set(), "region": set(), "okved": set()}
    if rad_identity and company_name_key(rad_identity["name"]) == company_name_key(facts.company_name):
        fields["inn"].add(rad_identity["inn"])
        suffix = normalize_company(identity[rad_identity.end():])
    elif mention := _company_mention(facts.company_name, quote):
        suffix = quote[mention.end():]
        if (address := POSTAL_ADDRESS.match(suffix)) and not UNRELATED_ADDRESS.search(address[0]):
            suffix = suffix[address.end():]
    else:
        return "Цитата об ИНН или других реквизитах относится к другой компании"

    # Each labelled field has to follow the company name or another field in its record.
    while field := COMPANY_FIELDS.match(suffix):
        for label, value in field.groupdict().items():
            if value:
                fields[label].add(value.strip())
        suffix = suffix[field.end():]

    inns = set(INN.findall(identity))
    if facts.inn:
        if not is_valid_inn(facts.inn):
            return "ИНН победителя не прошёл проверку контрольных цифр"
        if inns != {facts.inn} or fields["inn"] != {facts.inn}:
            return "ИНН в исходном тексте не привязан однозначно к победителю"
    elif inns:
        return "ИНН есть в цитате о победителе, но отсутствует в ответе модели"

    if facts.company_region and fields["region"] != {normalize_text(facts.company_region).rstrip(".")}:
        return "Цитата не подтверждает регион регистрации победителя"
    if facts.company_okved and fields["okved"] != {facts.company_okved}:
        return "Цитата не подтверждает ОКВЭД победителя"
    return None


UNCONFIRMED_TENDER_IDENTITY = "Контекст цитаты о реквизитах не подтверждает связь с победителем этого лота"


def _identity_start_for_lot(text: str, quote: str, purchase: str, lot: str) -> int | None:
    for mention in re.finditer(rf"(?<!\w){re.escape(quote)}(?!\w)", text):
        preceding = normalize_lot(text[:mention.start()])
        purchases = PURCHASE_REFERENCE.findall(preceding)
        if purchases and purchases[-1] != purchase:
            continue
        lots = LOT_REFERENCE.findall(preceding)
        if lots and (lots[-1][0] or lots[-1][1]) != lot:
            continue
        line_start = text.rfind("\n", 0, mention.start()) + 1
        previous_line_start = text.rfind("\n", 0, max(0, line_start - 1)) + 1
        previous_line = text[previous_line_start:line_start].strip()
        if (CUSTOMER_ROLE.match(text[line_start:mention.end()])
                or CUSTOMER_ROLE.fullmatch(previous_line)):
            continue
        return mention.start()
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


def _decision_fragments(text: str) -> Iterator[tuple[int, str]]:
    start = 0
    for boundary in DECISION_BREAK.finditer(text):
        yield start, text[start:boundary.start()]
        start = boundary.end()
    yield start, text[start:]


def validate_separate_cancellation(text: str, target: CancellationTarget) -> ProtocolValidation:
    if not 1 <= target.published_revision < target.cancellation_revision:
        return ProtocolValidation(error="Не подтверждена более высокая ревизия отмены")
    normal = normalize_lot(text)
    purchase = {target.purchase_number}
    lot = {normalize_lot(target.lot)}
    protocol = {normalize_lot(target.protocol_number)}
    if (set(PURCHASE_REFERENCE.findall(normal)) != purchase or _lot_references(normal) != lot
            or set(TARGET_PROTOCOL.findall(normal)) != protocol or OTHER_LOTS.search(normal)):
        return ProtocolValidation(error="Отмена не указывает однозначно на итоговый протокол закупки и лота")

    evidence = []
    for start, fragment in _decision_fragments(text):
        clause = normalize_lot(fragment)
        if (len(TARGET_PROTOCOL.findall(clause)) != 1 or set(PURCHASE_REFERENCE.findall(clause)) != purchase
                or _lot_references(clause) != lot):
            continue
        # A request or draft may quote an operative clause without making it a decision.
        if FINAL_CANCELLATION.fullmatch(clause) and not NON_FINAL_WINNER_HEADING.search(text[:start]):
            evidence.append((fragment.strip(), start + len(fragment) - len(fragment.lstrip())))
    if len(evidence) != 1:
        return ProtocolValidation(error="Нет однозначной дословной цитаты об отмене итогового решения")
    quote, start = evidence[0]
    return ProtocolValidation(revision=target.cancellation_revision, cancellation=quote, cancellation_start=start)


def _non_final_winner_context(decision: str, marker: re.Match) -> bool:
    prefix = QUOTED_COMPANY.sub("", decision[:marker.start()])
    return bool(DECISION_REQUEST.search(prefix) or NON_FINAL_WINNER.search(prefix))


def _winner_references(
    decision: str, *, company_name: str | None = None,
) -> tuple[set[tuple[str, str | None]], set[str]]:
    """Extract the immediate subject of the decision and any joint winner."""
    decision = normalize_company(decision)
    markers = list(WINNER.finditer(decision))
    if not markers:
        return set(), set()
    companies = sorted(
        [*QUOTED_COMPANY.finditer(decision), *UNQUOTED_WINNER.finditer(decision)], key=lambda m: m.start(),
    )
    names = set()
    bids = set()
    for index, marker in enumerate(markers):
        if _non_final_winner_context(decision, marker):
            continue
        previous = next((company for company in reversed(companies) if company.end() <= marker.start()), None)
        if previous and marker[0].startswith(("признан", "выиграл")):
            gap = decision[previous.end():marker.start()]
            inn = WINNER_INN.match(gap)
            if not (gap[inn.end():] if inn else gap).strip(" ,)"):
                names.add((_mentioned_company_key(previous), inn["inn"] if inn else None))
                continue
        if marker[0].startswith("выиграл"):
            continue
        end = markers[index + 1].start() if index + 1 < len(markers) else len(decision)
        subject = decision[marker.end():end].lstrip(" ,:–—-")
        if scored := SCORED_PROPOSAL.match(subject):
            subject = subject[scored.end():]
        if bid := WINNING_BID.match(subject):
            bids.add(bid["bid"])
            following = subject[bid.end():]
        else:
            winner = QUOTED_COMPANY.match(subject) or UNQUOTED_WINNER.match(subject)
            if not winner and company_name:
                mention = _company_mention(company_name, subject)
                if mention and mention.start() == 0:
                    winner = mention
            if not winner:
                continue
            inn = (
                WINNER_INN.match(subject, winner.end())
                or WINNER_INN_WITH_REGISTERED_NAME.match(subject, winner.end())
            )
            names.add((_mentioned_company_key(winner), inn["inn"] if inn else None))
            following = subject[inn.end() if inn else winner.end():]
        if conjunction := re.match(r"[\s,)]*и\s+", following):
            extra = following[conjunction.end():]
            if another := QUOTED_COMPANY.match(extra) or UNQUOTED_WINNER.match(extra):
                names.add((_mentioned_company_key(another), None))
            elif other_bid := WINNING_BID.match(extra):
                bids.add(other_bid["bid"])
    return names, bids


def _linked_bid(text: str, facts: TenderFacts) -> str | None:
    identity = normalize_company(facts.identity_evidence or "")
    row_reference = BID_ROW.match(identity)
    if not row_reference:
        return None
    mention = _company_mention(facts.company_name, identity[row_reference.end():])
    if not mention or mention.start() != 0:
        return None
    bid = row_reference["bid"]
    matching_rows = set()
    for line in re.finditer(r"[^\r\n]+", text):
        row = normalize_company(line[0])
        if not (reference := BID_ROW.match(row)) or reference["bid"] != bid:
            continue
        preceding = normalize_lot(text[:line.start()])
        nearby_lots = LOT_REFERENCE.findall(preceding)[-1:]
        nearby_purchases = PURCHASE_REFERENCE.findall(preceding)[-1:]
        if nearby_lots and (nearby_lots[0][0] or nearby_lots[0][1]) != normalize_lot(facts.lot):
            continue
        if nearby_purchases and nearby_purchases != [facts.purchase_number]:
            continue
        matching_rows.add(row)
        if len(matching_rows) > 1:
            return None
    if not matching_rows:
        return None
    row = matching_rows.pop()
    if not row.startswith(identity) or not _company_mention(facts.company_name, row):
        return None
    if set(INN.findall(row)) - {facts.inn}:
        return None
    return bid


def _fragments_for_lot(text: str, facts: TenderFacts, lot: str) -> Iterator[str]:
    purchases, lots = {facts.purchase_number}, {lot}
    for fragment in DECISION_BREAK.split(text):
        decision = normalize_lot(fragment)
        purchase_refs = set(PURCHASE_REFERENCE.findall(decision))
        if purchase_refs and purchase_refs != purchases:
            purchases, lots = purchase_refs, set()
        if lot_refs := _lot_references(decision):
            lots = lot_refs
        if purchases == {facts.purchase_number} and lots == {lot} and not OTHER_LOTS.search(decision):
            yield fragment


def _has_conflicting_winner(text: str, facts: TenderFacts, lot: str, linked_bid: str | None) -> bool:
    expected = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    for fragment in _fragments_for_lot(text, facts, lot):
        decision = normalize_lot(fragment)
        if NEGATED.search(decision) or CONDITIONAL_CANCELLATION.search(decision):
            continue
        names, bids = _winner_references(decision)
        if bids - {linked_bid} or any(
            name not in expected or (facts.inn and inn and inn != facts.inn) for name, inn in names
        ):
            return True
    return False


def _has_same_name_participants(text: str, facts: TenderFacts, lot: str) -> bool:
    names = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    name = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(names)))})(?!\w)")
    # Include the INN from the validated identity quote so a second document row
    # can disprove an otherwise plausible match.
    inns = {facts.inn} if facts.inn else set()
    for fragment in _fragments_for_lot(text, facts, lot):
        for match in RAD_COMPANY_AND_INN.finditer(fragment):
            if company_name_key(match["name"]) in names:
                inns.add(match["inn"])
        # A PDF can omit the space between the legal form and the opening quote.
        normalized = company_name_key(QUOTED_COMPANY.sub(r"\1 \2", normalize_company(fragment)))
        for mention in name.finditer(normalized):
            suffix = normalized[mention.end():]
            if (address := POSTAL_ADDRESS.match(suffix)) and not UNRELATED_ADDRESS.search(address[0]):
                suffix = suffix[address.end():]
            if direct_inn := PARTICIPANT_INN.match(suffix):
                inns.add(direct_inn["inn"])
            while field := COMPANY_FIELDS.match(suffix):
                if field["inn"]:
                    inns.add(field["inn"])
                suffix = suffix[field.end():]
        if len(inns) > 1:
            return True
    return False


def _later_decisions(before: str, tail: str, purchase: str, lot: str) -> tuple[tuple[str, int] | None, set[int], bool]:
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
    for start, fragment in _decision_fragments(tail):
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
            start += header.end()
        cancellation = (fragment.strip(), len(before) + start + len(fragment) - len(fragment.lstrip()))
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
        return ProtocolValidation(revision=revision, cancellation=evidence, cancellation_start=text.index(evidence))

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
    names, bids = _winner_references(decision, company_name=facts.company_name)
    named = any(name == company_name_key(facts.company_name) for name, _ in names)
    linked_bid = _linked_bid(text, facts)
    if not named and (not linked_bid or bids != {linked_bid}):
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
        quote, start = cancellation
        return ProtocolValidation(revision=later_revision, cancellation=quote, cancellation_start=start)
    if _has_conflicting_winner(text, facts, lot, linked_bid):
        return ProtocolValidation(error="В протоколе указаны разные победители одной закупки и лота")
    if marker[0].startswith("признать") and not (
        WINNER_AUTHORITY.search(context[:marker.start()]) or WINNER_AUTHORITY.search(preceding)
    ):
        return ProtocolValidation(error="Формулировка о победителе не входит в подтверждённое итоговое решение")
    if len(prior_versions) > 1 or facts.revision not in (None, revision):
        return ProtocolValidation(error="Ревизия не подтверждена однозначно в исходном документе")

    if error := validate_identity(text, facts):
        return ProtocolValidation(revision=revision, error=error)
    identity_start = _identity_start_for_lot(text, facts.identity_evidence, facts.purchase_number, lot)
    if identity_start is None:
        return ProtocolValidation(error=UNCONFIRMED_TENDER_IDENTITY)
    decision_names, decision_bids = _winner_references(context, company_name=facts.company_name)
    expected_names = {company_name_key(facts.company_name), company_name_key(winner_registry_name(facts))}
    decision_inns = {inn for name, inn in decision_names if name in expected_names and inn}
    if decision_inns and decision_inns != {facts.inn}:
        return ProtocolValidation(error="ИНН из решения не совпадает с подтверждёнными реквизитами победителя")
    if _has_same_name_participants(text, facts, lot):
        confirmed_bid = linked_bid and decision_bids == {linked_bid}
        if not (decision_inns or confirmed_bid):
            return ProtocolValidation(
                error="В лоте найдены одноимённые участники с разными ИНН. Нужен ИНН или номер заявки победителя в решении."
            )
    return ProtocolValidation(revision=revision, identity_start=identity_start)
