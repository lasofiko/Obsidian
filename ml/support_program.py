"""Verify an official Moscow selection and preselect SMEs in manufacturing."""

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from collectors.support_programs import DOCUMENTS_API, INSTITUTION_ID, amendment_targets, order_reference
from ml.entity_resolver import is_valid_inn, normalize_text
from shared.contracts import Company, EvidenceKind, LocatedEvidence, RawRecord


MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря",
)
ISSUER = "Департамент предпринимательства и инновационного развития города Москвы"
ISSUER_HEADER = re.compile(r"\b" + r"\s+".join(ISSUER.split()) + r"\b", re.I)
ORDER_HEADER = re.compile(
    r"\bприказ[\s*]*(?:дата\s*:[\s*]*)?(?P<day>[0-9]{2})\.(?P<month>[0-9]{2})\.(?P<year>[0-9]{4})"
    r"[\s*]*№\s*:?[\s*]*(?P<number>[ПP]\s*[-–—]\s*[0-9]{2}\s*[-–—]\s*[0-9]{2}\s*"
    r"[-–—]\s*[0-9]+\s*/\s*[0-9]{2})\b",
    re.I,
)
SELECTION_TITLE = re.compile(
    r"\bо\s+проведении\s+отбора\s+в\s+[0-9]{4}\s+году\s+получателей\s+грантов\s+из\s+бюджета"
    r"\s+города\s+москвы\s+среди\s+участников\s+инновационного\s+кластера\b",
    re.I,
)
DECISION = re.compile(
    r"\bпровести\s+отбор\s+среди\s+участников\s+инновационного\s+кластера\s+на\s+территории"
    r"\s+города\s+москвы\s+из\s+числа\s+субъектов\s+малого\s+и\s+среднего\s+предпринимательства\b",
    re.I,
)
CANCELLED_OR_DRAFT = re.compile(
    r"(?m)^[ \t#*]*(?:проект\s+приказа|черновик)\b"
    r"|\b(?:отбор\s+(?:отмен[её]н|признан\s+несостоявшимся)|"
    r"отменить\s+(?:проведение\s+)?отбор|при[её]м\s+заявок\s+(?:приостановлен|отмен[её]н))\b",
    re.I,
)
WINDOW = re.compile(
    rf"\bс\s+(?P<start_day>[0-9]{{1,2}})\s+(?P<start_month>{'|'.join(MONTHS)})\s+"
    r"(?P<start_year>[0-9]{4})\s*г(?:\.|ода)?\s+с\s+(?P<start_hour>[0-9]{1,2})\s*:\s*"
    r"(?P<start_minute>[0-9]{2})\s+по\s+московскому\s+времени\s+по\s+"
    rf"(?P<end_day>[0-9]{{1,2}})\s+(?P<end_month>{'|'.join(MONTHS)})\s+"
    r"(?P<end_year>[0-9]{4})\s*г(?:\.|ода)?\s+до\s+(?P<end_hour>[0-9]{1,2})\s*:\s*"
    r"(?P<end_minute>[0-9]{2})\s+по\s+московскому\s+времени\s+включительно\b",
    re.I,
)
MANUFACTURING_BRANCH = re.compile(
    r"\bв\s+качестве\s+(?P<kind>основного|дополнительного)\s+вида\s+экономической\s+деятельности"
    r"[^.!?]{0,650}?\bобрабатывающему\s+производству\b",
    re.I,
)
EXCLUSIONS = re.compile(
    r"\s*\(\s*за\s+исключением\s+видов\s+экономической\s+деятельности,?\s+классифицируемых\s+"
    r"в\s+соответствии\s+с\s+общероссийским\s+классификатором\s+видов\s+экономической\s+деятельности\s+"
    r"по\s+группам\s+(?P<first>[0-9]{2}\.[0-9]{2})\s*[-–—]\s*(?P<last>[0-9]{2}\.[0-9]{2}),\s*"
    r"классам\s+(?P<classes>[0-9]{2}(?:\s*(?:,|и)\s*[0-9]{2})*)\s*\)",
    re.I,
)
REGISTRATION_MINIMUM = re.compile(
    r"\bпродолжительность\s+регистрации\s+участника\s+кластера\s+в\s+качестве\s+юридического\s+лица"
    r"\s+или\s+индивидуального\s+предпринимателя\s+составляет\s+не\s+менее\s+"
    r"(?P<months>[0-9]{1,3})\s+месяцев\s+до\s+дня\s+подачи\s+заявки\b",
    re.I,
)
CREDIT_COSTS = re.compile(
    r"\bуплат[а-яё]*\s+процентов\s+по\s+кредитам\s+на\s+покупку\s+оборудования\s+и\s*/?\s*"
    r"\(?или\)?\s*на\s+поддержку\s+и\s+развитие\s+деятельности\b",
    re.I,
)
OKVED = re.compile(r"[0-9]{2}(?:\.[0-9]{1,2}){0,2}")
SHA256 = re.compile(r"[a-f0-9]{64}")
TOP_LEVEL_POINT = re.compile(r"(?m)^[ \t]*(?P<point>[0-9lI]+)[.,][ \t]+")
SUB_POINT = re.compile(r"(?m)^[ \t]*[0-9lI]+[.,][0-9lI]+\.[ \t]+")
AMENDMENT_HEADING = re.compile(r"\s*внести\s+изменени\w*\s+в\s+приказ\b", re.I)
PRINTED_ORDER = re.compile(
    r"[ПP]\s*[-–—_]\s*[1lI][8в]\s*[-–—_]\s*[1lI][2z]\s*[-–—_]\s*"
    r"(?P<serial>[0-9збz]{2,6})\s*[/1lI]\s*(?P<year>[0-9збz]{2})(?!\w)",
    re.I,
)
INSPECTION_DELEGATION = re.compile(
    r"пункт\s+1\.4\s+приказа\b.{1,190}?\bдополнить\s+абзацем\s+(?:11|ll)\s+в\s+след\w*\s+редакции"
    r"\s*:\s*[«<\"]?\s*уполномочить\s+государственное\s+бюджетное\s+.{1,180}?"
    r"\bна\s+проведение\s+выездн\w*\s+проверочн\w*\s+мероприяти\w*\s+в\s+целях"
    r"\s+подтверждени\w*\s+соответстви\w*\s+участников\s+\w+\s+и\s+\w+\s+оборудования"
    r"\s+требованиям\s+и\s+условиям,?\s+установленным\s+постановлением\s+правительства\s+москвы"
    r"\b.{1,120}?358[-–—]пп,\s+а\s+также\s+на\s+составление\s+актов\s+о\s+результатах"
    r"\s+проведени\w*\s+выездного\s+проверочного"
    r"\s+мероприятия[.>»\")\s]*",
    re.I,
)
OPERATIVE_TERMS = re.compile(r"\b(?:оквэд|срок\w*\s+при[её]ма|при[её]м\w*\s+заявок|"
                             r"заменить|исключить|отменить|новых\s+услови\w*)\b", re.I)
MOSCOW_REGIONS = {"77", "москва", "г москва", "г. москва", "город москва"}

Stage = Literal["scheduled", "open", "closed"]
AssessmentStatus = Literal["preliminary_match", "outside_supported_branch", "insufficient_data", "not_open"]
AmendmentStatus = Literal["no_change", "requires_review"]


class UnsupportedSupportProgram(ValueError):
    """The input does not establish a supported selection and its conditions."""


@dataclass(frozen=True)
class SupportProgram:
    program_id: str
    order_number: str
    order_date: date
    opens_at: datetime
    closes_at: datetime
    excluded_groups: tuple[str, ...]
    excluded_classes: tuple[str, ...]
    minimum_registration_months: int
    evidence: tuple[LocatedEvidence, ...]

    def stage_at(self, now: datetime) -> Stage:
        if now.utcoffset() is None:
            raise ValueError("Для проверки срока приёма укажите время с часовым поясом")
        if now < self.opens_at:
            return "scheduled"
        if now > self.closes_at:
            return "closed"
        return "open"


@dataclass(frozen=True)
class SupportAssessment:
    program_id: str
    inn: str
    stage: Stage
    status: AssessmentStatus
    reason: str
    fields_to_verify: tuple[str, ...] = ()


def _window_date(match: re.Match, side: Literal["start", "end"]) -> datetime:
    month = MONTHS.index(match[f"{side}_month"].casefold()) + 1
    return datetime(
        int(match[f"{side}_year"]), month, int(match[f"{side}_day"]),
        int(match[f"{side}_hour"]), int(match[f"{side}_minute"]), tzinfo=MOSCOW,
    )


def _manufacturing_exclusions(match: re.Match) -> tuple[tuple[str, ...], tuple[str, ...]]:
    first_class, first_group = match["first"].split(".")
    last_class, last_group = match["last"].split(".")
    classes = tuple(sorted(set(re.findall(r"[0-9]{2}", match["classes"]))))
    if (first_class != last_class or int(first_group) > int(last_group)
            or any(not 10 <= int(value) <= 33 for value in (first_class, *classes))):
        raise UnsupportedSupportProgram("Не удалось однозначно определить исключения по ОКВЭД")
    groups = tuple(f"{first_class}.{code:02}" for code in range(int(first_group), int(last_group) + 1))
    return groups, classes


def _located(record: RawRecord, kind: EvidenceKind, start: int, end: int) -> LocatedEvidence:
    return LocatedEvidence.from_text(kind, record.text[start:end], record.source_url, record.text, start=start)


def _require_official_pdf(record: RawRecord) -> None:
    url = record.source_url
    if (url.scheme != "https" or url.host not in ("mos.ru", "www.mos.ru") or url.username or url.password
            or not (url.path or "").casefold().endswith(".pdf")):
        raise UnsupportedSupportProgram("Нужен оригинал приказа в PDF на официальном сайте Москвы")


def _official_card(record: RawRecord, kind: Literal["selection", "amendment"]) -> tuple[dict, str, date]:
    """Validate metadata bindings produced by the official-source collector."""
    _require_official_pdf(record)
    card = record.metadata.get("support_program")
    provenance = record.metadata.get("provenance")
    if not isinstance(card, dict) or not isinstance(provenance, dict):
        raise UnsupportedSupportProgram("Отсутствуют реквизиты официальной карточки приказа")
    card_id = card.get("card_id")
    if (record.metadata.get("document_type") != "support_program" or card.get("kind") != kind
            or type(card_id) is not int or card_id <= 0 or card.get("institution_id") != INSTITUTION_ID
            or card.get("card_url") != f"{DOCUMENTS_API}/{card_id}?expand=attachments"
            or card.get("attachment_url") != str(record.source_url) or card.get("title") != record.title
            or not record.title or not record.published_at or any(
                not isinstance(provenance.get(field), str) or not SHA256.fullmatch(provenance[field])
                for field in ("card_sha256", "pdf_sha256")
            ) or provenance.get("text_sha256") != hashlib.sha256(record.text.encode("utf-8")).hexdigest()):
        raise UnsupportedSupportProgram("Реквизиты карточки не подтверждают связь с исходным PDF")
    try:
        number, signed_on = order_reference(record.title)
    except ValueError as exc:
        raise UnsupportedSupportProgram(str(exc)) from exc
    if (card.get("number") != number or card.get("order_date") != signed_on.isoformat()
            or record.published_at.astimezone(MOSCOW).date() < signed_on):
        raise UnsupportedSupportProgram("Реквизиты приказа расходятся с официальной карточкой")
    return card, number, signed_on


def verify_support_amendment_reference(record: RawRecord, target_order_number: str) -> None:
    """Require the official amendment card to name this exact earlier order."""
    card, _, _ = _official_card(record, "amendment")
    targets = amendment_targets(record.title)
    if list(targets) != card.get("applies_to") or target_order_number.upper() not in targets:
        raise UnsupportedSupportProgram("Официальная карточка поправки не ссылается на указанный приказ")


def _printed_order_number(heading: str) -> str | None:
    match = PRINTED_ORDER.search(heading[:210])
    if not match:
        return None
    replacements = str.maketrans({"з": "3", "б": "6", "z": "2"})
    serial, year = (match[field].casefold().translate(replacements) for field in ("serial", "year"))
    return f"П-18-12-{serial}/{year}"


def assess_support_amendment(record: RawRecord, target_order_number: str) -> tuple[AmendmentStatus, str]:
    """Confirm a known administrative change or leave the targeted selection for review."""
    verify_support_amendment_reference(record, target_order_number)
    points = list(TOP_LEVEL_POINT.finditer(record.text))
    target_sections = []
    for index, point in enumerate(points):
        end = points[index + 1].start() if index + 1 < len(points) else len(record.text)
        section = record.text[point.end():end]
        if AMENDMENT_HEADING.match(section) and _printed_order_number(section) == target_order_number.upper():
            target_sections.append(section)
    if len(target_sections) == 1:
        section = target_sections[0]
        subpoints = list(SUB_POINT.finditer(section))
        if len(subpoints) == 1:
            clause = normalize_text(section[subpoints[0].end():])
            if INSPECTION_DELEGATION.fullmatch(clause) and not OPERATIVE_TERMS.search(clause):
                return "no_change", "Поправка к пункту 1.4 меняет полномочия по выездной проверке, без изменения отбора"
    return "requires_review", "Опубликованную поправку к приказу нужно проверить перед повторной публикацией"


def extract_support_program(record: RawRecord) -> SupportProgram:
    """Read the manufacturing branch of a Moscow grant selection from its official order."""
    _require_official_pdf(record)
    document = record.text
    issuer = ISSUER_HEADER.search(document, 0, 1000)
    order = ORDER_HEADER.search(document, issuer.end(), 1800) if issuer else None
    printed = None
    if order:
        printed_number = re.sub(r"\s+", "", order["number"].upper()).replace("P", "П").replace("–", "-").replace("—", "-")
        try:
            printed = printed_number, date(int(order["year"]), int(order["month"]), int(order["day"]))
        except ValueError as exc:
            raise UnsupportedSupportProgram("Некорректная дата приказа") from exc
    if "support_program" in record.metadata:
        _, number, order_date = _official_card(record, "selection")
        if printed and printed != (number, order_date):
            raise UnsupportedSupportProgram("Номер или дата в PDF расходятся с официальной карточкой")
    elif printed:
        number, order_date = printed
    else:
        raise UnsupportedSupportProgram("Не подтверждены реквизиты подписанного приказа")
    title = SELECTION_TITLE.search(document, order.end() if order else 0, 2300)
    decision = DECISION.search(document, title.end(), 3500) if title else None
    if not decision or CANCELLED_OR_DRAFT.search(document):
        raise UnsupportedSupportProgram("Не найден однозначный действующий приказ о проведении отбора")

    windows = list(WINDOW.finditer(document))
    if not windows:
        raise UnsupportedSupportProgram("Приказ не подтверждает начало и окончание приёма по московскому времени")
    try:
        periods = {(_window_date(item, "start"), _window_date(item, "end")) for item in windows}
    except ValueError as exc:
        raise UnsupportedSupportProgram("Некорректная дата или время в приказе") from exc
    if len(periods) != 1:
        raise UnsupportedSupportProgram("В приказе указаны разные сроки приёма заявок")
    opens_at, closes_at = next(iter(periods))
    if not order_date <= opens_at.date() or not opens_at < closes_at:
        raise UnsupportedSupportProgram("Даты приказа и приёма заявок противоречат друг другу")

    branches = list(MANUFACTURING_BRANCH.finditer(document))
    conditions = set()
    scope_spans = []
    for branch in branches:
        exception = EXCLUSIONS.match(document, branch.end())
        if branch["kind"].casefold() != "основного" or not exception:
            raise UnsupportedSupportProgram("Не подтверждены условия ветви обрабатывающих производств")
        conditions.add(_manufacturing_exclusions(exception))
        scope_spans.append((branch.start(), exception.end()))
    if len(conditions) != 1:
        raise UnsupportedSupportProgram("Не найдено однозначное правило для основного ОКВЭД производства")

    minimums = list(REGISTRATION_MINIMUM.finditer(document))
    months = {int(item["months"]) for item in minimums}
    credit = CREDIT_COSTS.search(document)
    if len(months) != 1 or 0 in months or not credit:
        raise UnsupportedSupportProgram("Не подтверждены минимальный срок регистрации и связь с кредитными затратами")

    groups, classes = next(iter(conditions))
    return SupportProgram(
        program_id=f"mos:grant:{number}",
        order_number=number,
        order_date=order_date,
        opens_at=opens_at,
        closes_at=closes_at,
        excluded_groups=groups,
        excluded_classes=classes,
        minimum_registration_months=next(iter(months)),
        evidence=(
            _located(record, "decision", decision.start(), decision.end()),
            _located(record, "date", windows[0].start(), windows[0].end()),
            _located(record, "scope", *scope_spans[0]),
            _located(record, "scope", minimums[0].start(), minimums[0].end()),
            _located(record, "scope", credit.start(), credit.end()),
        ),
    )


def assess_support_company(program: SupportProgram, company: Company, *, now: datetime) -> SupportAssessment:
    """Preselect a row from the SME registry, without determining eligibility for a grant."""
    stage = program.stage_at(now)

    def result(status: AssessmentStatus, reason: str, checks: tuple[str, ...] = ()) -> SupportAssessment:
        return SupportAssessment(program.program_id, company.inn, stage, status, reason, checks)

    if stage != "open":
        return result("not_open", "Приём заявок ещё не начался" if stage == "scheduled" else "Приём заявок завершён")
    if not is_valid_inn(company.inn) or company.as_of > now.astimezone(MOSCOW).date():
        return result("insufficient_data", "Запись МСП не подтверждена на дату оценки")
    if not company.region:
        return result("insufficient_data", "В записи МСП не определён регион регистрации")
    if normalize_text(company.region) not in MOSCOW_REGIONS:
        return result("outside_supported_branch", "Регион регистрации не совпал с московской подборкой")

    okved = company.main_okved
    if not okved or not OKVED.fullmatch(okved):
        return result("insufficient_data", "В записи МСП не подтверждён основной ОКВЭД")
    activity_class = okved.split(".")[0]
    if (not 10 <= int(activity_class) <= 33 or activity_class in program.excluded_classes
            or any(okved == group or okved.startswith(group + ".") for group in program.excluded_groups)):
        return result("outside_supported_branch", "Основной ОКВЭД не входит в проверяемую производственную ветвь")
    if any(group.replace(".", "").startswith(okved.replace(".", "")) for group in program.excluded_groups):
        return result("insufficient_data", "Для проверки исключений нужна более точная группа основного ОКВЭД")

    return result(
        "preliminary_match",
        "Регион регистрации и основной ОКВЭД совпали с предварительной подборкой. "
        "Есть повод уточнить потребность в финансировании оборудования или развития.",
        (
            "Актуальное участие в Московском инновационном кластере и деятельность в Москве",
            f"Регистрация не менее {program.minimum_registration_months} месяцев до подачи заявки",
            "Наличие и допустимость затрат, цель кредита и фактическая уплата процентов",
            "Остальные требования отбора, включая условия по зарплате, задолженности и статусу компании",
        ),
    )
