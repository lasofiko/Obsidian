"""Extract supported debt awards from commercial court acts."""
import re
from datetime import date

from backend.models.contracts import Candidate, RawDocument
from ml.entity_resolver import CompanyLookup, CompanyQuery, CompanyRegistry, company_name_key, resolve_company
from shared.contracts import LocatedEvidence

EVENT_TYPE = "court_enforcement"
OFFICIAL_DOMAINS = ("arbitr.ru", "roskazna.gov.ru")
TITLE = re.compile(r"(?im)^[ \t]*р[ \t]*е[ \t]*ш[ \t]*е[ \t]*н[ \t]*и[ \t]*е[ \t]*$")
COURT = re.compile(r"\bарбитражный\s+суд\b", re.I)
CASE_NUMBER = r"[АA][0-9]{1,3}-[0-9]+/(?:20[0-9]{2}|[0-9]{2})(?:-[0-9]+){0,4}(?![\w/–-])"
CASE = re.compile(rf"\bдело\s*№\s*(?P<number>{CASE_NUMBER})", re.I)
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря",
)
DATE_VALUE = (
    r"[«\"]?(?P<day>[0-9]{1,2})[»\"]?"
    rf"(?:[ \t]+(?P<month>{'|'.join(MONTHS)})[ \t]+|\.(?P<numeric_month>[0-9]{{1,2}})\.)"
    r"(?P<year>20[0-9]{2})(?!\d)"
)
DATE = re.compile(rf"(?im)^[ \t]*(?:г\.[ \t]*[а-яё][а-яё .-]*[ \t]+)?{DATE_VALUE}")
DATE_AFTER_CASE = re.compile(rf"[ \t]+{DATE_VALUE}", re.I)
DOT_DATE = r"[0-9]{1,2}\.[0-9]{1,2}\.20[0-9]{2}"
OPERATIVE = re.compile(r"(?im)^[ \t]*(?:суд[ \t]+)?р[ \t]*е[ \t]*ш[ \t]*и[ \t]*л[ \t]*:[ \t]*")
REJECTION = re.compile(r"\b(?:отказать|отказано|отменить|прекратить\s+производство)\b", re.I)
QUOTED_NAME = r'(?:«[^»]+»|"[^"]+"|„[^“]+“)'
NAME = (
    r"(?:ООО|АО|ПАО|ЗАО|ОАО|общество\s+с\s+ограниченной\s+ответственностью|"
    r"акционерное\s+общество|публичное\s+акционерное\s+общество)"
    rf"\s*{QUOTED_NAME}"
)
INN = re.compile(r"\bинн\s*[:№]?\s*(?P<inn>[0-9]{10}|[0-9]{12})(?!\d)", re.I)
DETAILS = r"(?:\s*\([^()]{1,250}\))?"
COMMAND = r"^[ \t]*(?:[0-9]+[.)][ \t]*)?взыскать\b"
AWARD = re.compile(rf"(?im){COMMAND}")
DEBTOR = re.compile(rf"\s+с\s+(?P<name>{NAME})(?P<details>{DETAILS})\s+(?P<direction>в\s+пользу|в\s+доход)\b", re.I)
DEFENDANT = re.compile(rf"\b(?:к\s+ответчику|ответчик)\s*:\s*(?P<name>{NAME})(?P<details>{DETAILS})", re.I)
AWARD_END = re.compile(rf"(?im){COMMAND}|^[ \t]*решение\s+может\s+быть\s+обжаловано\b|^[ \t]*судья\b")
DEBT = re.compile(
    rf"\s+[^\W\d_]+(?:[\s-]+[^\W\d_]+)*\s*{QUOTED_NAME}{DETAILS}\s*,?\s*"
    r"(?:задолженность|основной\s+долг)\s+в\s+(?:размере|сумме)\s+"
    r"(?P<rubles>[0-9][0-9\s]{0,40})(?:[.,](?P<fraction>[0-9]{1,2}))?\s*"
    r"(?:\([^()]{1,180}\)\s*)?руб(?:лей\b|ля\b|ль\b|\.)"
    r"(?:\s+(?P<kopecks>[0-9]{1,2})\s*коп(?:еек\b|ейк[аи]\b|\.))?",
    re.I,
)

APPEAL_TITLE = re.compile(r"(?im)^[ \t]*постановление[ \t]*$")
APPEAL_COURT = re.compile(r"\bарбитражный\s+апелляционный\s+суд\b", re.I)
APPEAL_OPERATIVE = re.compile(r"(?im)^[ \t]*п[ \t]*о[ \t]*с[ \t]*т[ \t]*а[ \t]*н[ \t]*о[ \t]*в[ \t]*и[ \t]*л[ \t]*:[ \t]*")
APPEAL_CONFIRMATION = re.compile(
    rf"\s*решение\s+арбитражного\s+суда\s+[^\d,:;]{{1,90}}?\s+от\s+(?P<date>{DOT_DATE})"
    rf"\s+по\s+делу\s*№\s*(?P<number>{CASE_NUMBER})\s+оставить\s+без\s+изменения\s*[,;]\s*"
    r"апелляционную\s+жалобу\s*[-–—]\s*без\s+удовлетворения\s*\.", re.I,
)
APPEAL_CHANGE = re.compile(r"\b(?:отменить|изменить|прекратить\s+производство|в\s+части|частично)\b", re.I)
PARTY_LABEL = rf"[а-яё]+(?:[\s-]+[а-яё]+)*\s*{QUOTED_NAME}"
APPEAL_PARTIES = re.compile(
    rf"\bпо\s+иску\s*:?\s+(?P<creditor>{PARTY_LABEL})(?P<creditor_details>{DETAILS})\s+к\s+"
    rf"(?:ответчику\s*:\s*)?(?P<name>{NAME})(?P<details>\s*\([^()]{{1,250}}\))\s+о\s+взыскании\b", re.I,
)
RUBLE_AMOUNT = (
    r"\s+в\s+(?:размере|сумме)\s+(?P<rubles>[0-9][0-9\s]{0,40})"
    r"(?:[.,](?P<fraction>[0-9]{1,2}))?\s*руб(?:лей\b|ля\b|ль\b|\.)"
    r"(?:\s+(?P<kopecks>[0-9]{1,2})\s*коп(?:еек\b|ейк[аи]\b|\.))?"
)
DEBT_AMOUNT = re.compile(rf"\s+(?:задолженности|основного\s+долга){RUBLE_AMOUNT}", re.I)
APPEAL_AWARD = re.compile(
    rf"(?im)^[ \t]*решением\s+(?:арбитражного\s+суда\s+[^\d,:;]{{1,90}}?|суда(?:\s+первой\s+инстанции)?)"
    rf"\s+от\s+(?P<date>{DOT_DATE})(?:\s+по\s+делу\s*№\s*(?P<number>{CASE_NUMBER}))?\s+"
    rf"требования\s+(?P<creditor>{PARTY_LABEL})(?P<creditor_details>{DETAILS})\s+о\s+взыскании\s+с\s+"
    rf"(?P<name>{NAME})(?P<details>{DETAILS})",
)
APPEAL_AWARD_END = re.compile(
    r"(?:\s*,\s*процентов\s+за\s+пользование\s+чужими\s+денежными\s+средствами"
    rf"(?:\s+за\s+период\s+с\s+{DOT_DATE}\s+по\s+{DOT_DATE})?{RUBLE_AMOUNT})?"
    r"\s*[-–—]\s*удовлетворены\s*\.", re.I,
)


def _case_number(value: str) -> str:
    stem, suffix = value.upper().replace("A", "А").split("/", 1)
    year = suffix.split("-", 1)[0]
    return f"{stem}/{year if len(year) == 4 else '20' + year}"


def _is_positive_amount(amount: re.Match) -> bool:
    return any(int("".join(amount[field].split())) for field in ("rubles", "fraction", "kopecks") if amount[field])


def _evidence(document, kind, start, end):
    fragment = document.text[start:end]
    start += len(fragment) - len(fragment.lstrip())
    return LocatedEvidence.from_text(kind, fragment, document.source.url, document.text, start=start)


def _unverified(reason: str) -> Candidate:
    return Candidate(status="unverified", event_type=EVENT_TYPE, reason=reason)


def _candidate(name, inn, number, decision_date, items, *, registry, lookup, raise_on_dependency_error,
               appeal_date=None):
    company, reason = resolve_company(CompanyQuery(name, inn), registry=registry, lookup=lookup,
                                      raise_on_dependency_error=raise_on_dependency_error)
    description = f"Решение арбитражного суда о взыскании задолженности по делу № {number}."
    if appeal_date:
        description += f" Апелляция от {appeal_date:%d.%m.%Y} оставила решение от {decision_date:%d.%m.%Y} без изменения."
    if company:
        reason = "Взыскание задолженности подтверждено решением, должник найден в реестре МСП"
        if appeal_date:
            reason = "Апелляция оставила взыскание задолженности без изменения, должник найден в реестре МСП"
    elif "ИНН победителя отсутствует" in reason:
        reason = "ИНН должника отсутствует в локальном реестре МСП"
    return Candidate(
        status="verified" if company else "unverified", reason=reason, revision=2 if appeal_date else 1,
        event_type=EVENT_TYPE, event_key=f"court:{number}:{decision_date}:{inn}",
        inn=inn, company_name=company.name if company else name, event_date=decision_date,
        description=description, evidence=items[0].quote, evidence_items=items,
    )


def extract_court_act(
    document: RawDocument, *, registry: CompanyRegistry | None, lookup: CompanyLookup | None,
    raise_on_dependency_error: bool,
) -> Candidate:
    url = document.source.url
    host = url.host or ""
    if url.scheme != "https" or not any(host == domain or host.endswith("." + domain) for domain in OFFICIAL_DOMAINS):
        return _unverified("Нужен оригинал судебного акта из официального источника")

    text = document.text
    title = TITLE.search(text, 0, min(len(text), 1500))
    appeal_title = APPEAL_TITLE.search(text, 0, min(len(text), 1500))
    is_appeal = bool(appeal_title and APPEAL_COURT.search(text, 0, appeal_title.start()))
    if is_appeal:
        title = appeal_title
    elif not title or not COURT.search(text, 0, title.start()):
        return _unverified("Не найден заголовок решения арбитражного суда")
    case = CASE.search(text, title.end(), title.end() + 700)
    if not case:
        return _unverified("В судебном акте не указан номер дела")
    case_line = text.rfind("\n", title.end(), case.start()) + 1
    dated = (
        DATE.match(text, max(title.end(), case_line), case.start())
        or DATE_AFTER_CASE.match(text, case.end())
        or DATE.search(text, case.end(), case.end() + 400)
    )
    if not dated:
        return _unverified("В заголовке не указана дата судебного акта")
    try:
        month = int(dated["numeric_month"]) if dated["numeric_month"] else MONTHS.index(dated["month"].lower()) + 1
        decision_date = date(int(dated["year"]), month, int(dated["day"]))
    except ValueError:
        return _unverified("Некорректная дата судебного акта")

    header_proof = min(case.start(), dated.start()), max(case.end(), dated.end())
    number = _case_number(case["number"])
    if is_appeal:
        return _extract_appeal(document, number, decision_date, header_proof, registry=registry, lookup=lookup,
                               raise_on_dependency_error=raise_on_dependency_error)

    operative = list(OPERATIVE.finditer(text, dated.end()))
    if len(operative) != 1 or REJECTION.search(text, operative[0].end()):
        return _unverified("Резолютивная часть отсутствует или требует ручной проверки")
    awards = []
    debts = []
    for command in AWARD.finditer(text, operative[0].end()):
        award = DEBTOR.match(text, command.end())
        if not award:
            return _unverified("Формулировка взыскания не определяет должника однозначно")
        awards.append(award)
        end = AWARD_END.search(text, award.end())
        stop = end.start() if end else len(text)
        amount = DEBT.match(text, award.end(), stop) if "пользу" in award["direction"].lower() else None
        if amount and _is_positive_amount(amount):
            debts.append((award, stop))
    if not debts:
        return _unverified("Резолютивная часть не подтверждает взыскание задолженности")
    if len({company_name_key(award["name"]) for award in awards}) != 1:
        return _unverified("Решение не определяет единственного должника")

    award, end = debts[0]
    name = award["name"]
    parties = [party for party in DEFENDANT.finditer(text, dated.end(), operative[0].start())
               if company_name_key(party["name"]) == company_name_key(name)]
    references = awards + parties
    inns = {match["inn"] for ref in references for match in INN.finditer(ref["details"])}
    if len(inns) != 1:
        return _unverified("ИНН должника отсутствует или указан неоднозначно")
    inn = inns.pop()
    identity = next(ref for ref in references if INN.search(ref["details"]))
    items = [
        _evidence(document, "decision", operative[0].start(), end),
        _evidence(document, "identity", identity.start(), identity.end()),
        _evidence(document, "date", *header_proof),
    ]
    return _candidate(name, inn, number, decision_date, items, registry=registry, lookup=lookup,
                      raise_on_dependency_error=raise_on_dependency_error)


def _extract_appeal(document, number, appeal_date, header_proof, *, registry, lookup, raise_on_dependency_error):
    text = document.text
    operative = list(APPEAL_OPERATIVE.finditer(text, header_proof[1]))
    if len(operative) != 1:
        return _unverified("Не найдена однозначная резолютивная часть апелляции")
    affirmation = APPEAL_CONFIRMATION.match(text, operative[0].end())
    if (not affirmation or _case_number(affirmation["number"]) != number
            or APPEAL_CHANGE.search(text, operative[0].end())):
        return _unverified("Апелляция не оставляет решение по этому делу без изменения")
    try:
        day, month, year = map(int, affirmation["date"].split("."))
        decision_date = date(year, month, day)
    except ValueError:
        return _unverified("Некорректная дата решения первой инстанции")
    if decision_date >= appeal_date:
        return _unverified("Дата апелляции не следует за датой решения первой инстанции")

    body_end = operative[0].start()
    parties = list(APPEAL_PARTIES.finditer(text, header_proof[1], body_end))
    if len(parties) != 1:
        return _unverified("Апелляция не определяет единственного ответчика по иску о взыскании")
    party, = parties
    inns = {item["inn"] for item in INN.finditer(party["details"])}
    if len(inns) != 1:
        return _unverified("ИНН ответчика не указан однозначно в апелляции")

    awards = list(APPEAL_AWARD.finditer(text, party.end(), body_end))
    if (len(awards) != 1 or awards[0]["date"] != affirmation["date"]
            or awards[0]["number"] and _case_number(awards[0]["number"]) != number):
        return _unverified("Апелляция не подтверждает единственное взыскание по решению первой инстанции")
    award, = awards
    if (company_name_key(award["name"]) != company_name_key(party["name"])
            or company_name_key(award["creditor"]) != company_name_key(party["creditor"])):
        return _unverified("Стороны решения о взыскании противоречат заголовку апелляции")
    award_inns = {item["inn"] for item in INN.finditer(award["details"])}
    creditor_inns = {item["inn"] for ref in (party, award) for item in INN.finditer(ref["creditor_details"])}
    if award_inns - inns or inns & creditor_inns:
        return _unverified("ИНН сторон в описании взыскания указан неоднозначно")
    amount = DEBT_AMOUNT.match(text, award.end(), body_end)
    satisfied = APPEAL_AWARD_END.match(text, amount.end(), body_end) if amount else None
    if not satisfied or not _is_positive_amount(amount):
        return _unverified("Из апелляции не следует удовлетворённое взыскание положительной суммы основного долга")

    items = [
        _evidence(document, "decision", operative[0].start(), affirmation.end()),
        _evidence(document, "identity", party.start(), party.end()),
        _evidence(document, "decision", award.start(), satisfied.end()),
        _evidence(document, "date", *header_proof),
    ]
    return _candidate(party["name"], inns.pop(), number, decision_date, items, registry=registry, lookup=lookup,
                      raise_on_dependency_error=raise_on_dependency_error, appeal_date=appeal_date)
