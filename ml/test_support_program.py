from datetime import date, datetime, timedelta, timezone
import hashlib

import pytest

from collectors.support_programs import DOCUMENTS_API, INSTITUTION_ID, amendment_targets
from ml.support_program import (
    MOSCOW, UnsupportedSupportProgram, assess_support_amendment, assess_support_company,
    extract_support_program, verify_support_amendment_reference,
)
from shared.contracts import Company, RawRecord


OPEN_PERIOD = (
    "с 10 ноября 2026 г. с 09:00 по московскому времени "
    "по 10 декабря 2026 г. до 16:45 по московскому времени включительно"
)
MANUFACTURING = (
    "в качестве основного вида экономической деятельности, относящегося "
    "к научным исследованиям и разработкам или к обрабатывающему производству "
    "(за исключением видов экономической деятельности, классифицируемых в соответствии с Общероссийским "
    "классификатором видов экономической деятельности по группам 11.01–11.05, классам 12 и 19)"
)
REGISTRATION = (
    "Продолжительность регистрации участника кластера в качестве юридического лица или индивидуального "
    "предпринимателя составляет не менее 12 месяцев до дня подачи заявки."
)
ORDER = f"""Департамент предпринимательства и инновационного развития города Москвы
ПРИКАЗ
06.11.2026 № П-18-12-123/26
О проведении отбора в 2026 году получателей грантов из бюджета города Москвы среди участников
инновационного кластера.
1. Провести отбор среди участников инновационного кластера на территории города Москвы
из числа субъектов малого и среднего предпринимательства.
Приём заявок {OPEN_PERIOD}.
Приложение. Отбор открыт {OPEN_PERIOD}.
Участник действует {MANUFACTURING}.
{REGISTRATION}
В форме указываются затраты в случае уплаты процентов по кредитам на покупку оборудования и (или)
на поддержку и развитие деятельности.
"""
NOW = datetime(2026, 12, 5, 11, 0, tzinfo=MOSCOW)
OFFICIAL = "https://www.mos.ru/upload/documents/files/demo/order.pdf"


def record(text=ORDER, url=OFFICIAL):
    return RawRecord(source="Официальный приказ", source_url=url, source_record_id="sample-moscow-order", text=text)


def company(**changes):
    return Company.model_validate({
        "inn": "7700000009", "name": 'ООО "Учебный завод"', "region": "г. Москва",
        "main_okved": "28.41", "additional_okveds": [], "as_of": "2026-11-10",
    } | changes)


def test_extracts_time_branch_and_grant_proof_from_the_document():
    original = record()
    program = extract_support_program(original)
    assert program.order_number == "П-18-12-123/26"
    assert program.program_id == "mos:grant:П-18-12-123/26"
    assert program.order_date == date(2026, 11, 6)
    assert program.opens_at == datetime(2026, 11, 10, 9, 0, tzinfo=MOSCOW)
    assert program.closes_at == datetime(2026, 12, 10, 16, 45, tzinfo=MOSCOW)
    assert program.excluded_groups == ("11.01", "11.02", "11.03", "11.04", "11.05")
    assert program.excluded_classes == ("12", "19")
    assert program.minimum_registration_months == 12
    assert {item.kind for item in program.evidence} == {"decision", "date", "scope"}
    assert all(item.matches(original.source_url, original.text) for item in program.evidence)


def test_preliminary_match_never_implies_eligibility():
    program = extract_support_program(record())
    assessment = assess_support_company(program, company(), now=NOW)
    assert (assessment.status, assessment.stage, assessment.inn) == ("preliminary_match", "open", "7700000009")
    assert any("кластере" in field for field in assessment.fields_to_verify)
    assert any("12 месяцев" in field for field in assessment.fields_to_verify)
    assert any("уплата процентов" in field for field in assessment.fields_to_verify)


@pytest.mark.parametrize("changes, status", [
    ({"main_okved": "11.04.1"}, "outside_supported_branch"),
    ({"main_okved": "11.06"}, "preliminary_match"),
    ({"main_okved": "11.0"}, "insufficient_data"),
    ({"main_okved": "11"}, "insufficient_data"),
    ({"main_okved": "12.00"}, "outside_supported_branch"),
    ({"main_okved": "19.20"}, "outside_supported_branch"),
    ({"main_okved": "62.01", "additional_okveds": ["28.41"]}, "outside_supported_branch"),
    ({"region": "Московская область"}, "outside_supported_branch"),
    ({"region": None}, "insufficient_data"),
    ({"main_okved": None}, "insufficient_data"),
    ({"as_of": "2026-12-06"}, "insufficient_data"),
    ({"inn": "7700000000"}, "insufficient_data"),
])
def test_preselection_uses_main_activity_scope_and_registry_as_of(changes, status):
    program = extract_support_program(record())
    assert assess_support_company(program, company(**changes), now=NOW).status == status


def test_application_window_uses_moscow_time_and_includes_exact_end():
    program = extract_support_program(record())
    assert program.stage_at(program.opens_at - timedelta(seconds=1)) == "scheduled"
    assert program.stage_at(program.opens_at) == "open"
    assert program.stage_at(datetime(2026, 12, 10, 13, 45, tzinfo=timezone.utc)) == "open"
    closed = assess_support_company(program, company(), now=program.closes_at + timedelta(seconds=1))
    assert (closed.stage, closed.status) == ("closed", "not_open")
    with pytest.raises(ValueError, match="часовым поясом"):
        program.stage_at(datetime(2026, 12, 5))


@pytest.mark.parametrize("document", [
    record(url="https://mos.ru.example.org/archive/order.pdf"),
    record(url="https://www.mos.ru/news/item"),
    record(text=f"Проект приказа\n{ORDER}"),
    record(text=f"{ORDER}\nПриём заявок приостановлен."),
    record(text=ORDER.replace(OPEN_PERIOD, OPEN_PERIOD.replace("16:45", "17:45"), 1)),
    record(text=ORDER.replace(OPEN_PERIOD, OPEN_PERIOD.replace("10 ноября", "32 ноября"), 1)),
    record(text=ORDER.replace(OPEN_PERIOD, OPEN_PERIOD.replace("10 ноября", "5 ноября"))),
    record(text=ORDER.replace("основного вида", "дополнительного вида")),
    record(text=ORDER.replace(MANUFACTURING, MANUFACTURING.split(" (за исключением")[0])),
    record(text=f"{ORDER}\n{MANUFACTURING.replace('11.05', '11.06')}."),
    record(text=f"{ORDER}\n{REGISTRATION.replace('12 месяцев', '24 месяцев')}"),
], ids=["unofficial", "card-only", "draft", "suspended", "conflicting-window", "invalid-date", "before-order",
        "additional-okved", "no-exclusions", "conflicting-okved", "conflicting-registration"])
def test_unsupported_or_contradictory_documents_fail_closed(document):
    with pytest.raises(UnsupportedSupportProgram):
        extract_support_program(document)


AMENDMENT_TITLE = (
    "Приказ Департамента от 18 ноября 2026 г. № П-18-12-124/26 "
    "«О внесении изменений в приказы Департамента от 6 ноября 2026 г. № П-18-12-123/26 "
    "и от 7 ноября 2026 г. № П-18-12-125/26»"
)
AMENDMENT_TO_SELECTION = """2. Внести изменения в приказ Департамента от 6 ноября 2026 г. № П-18-12-123/26.
2.1. Пункт 1.4 приказа от 6 ноября 2026 г. № П-18-12-123/26 дополнить абзацем 11
в следующей редакции: «Уполномочить Государственное бюджетное учреждение города Москвы
на проведение выездных проверочных мероприятий в целях подтверждения соответствия участников кластера
и заявленного оборудования требованиям и условиям, установленным постановлением Правительства Москвы
от 15 марта 2022 г. № 358-ПП, а также на составление актов о результатах проведения выездного
проверочного мероприятия».
"""
AMENDMENT = """1. Внести изменения в приказ от 7 ноября 2026 г. № П-18-12-125/26.
1.1. В пункте 1.1 заменить срок приёма заявок.
""" + AMENDMENT_TO_SELECTION


def official_record(text, title, *, number, signed_on, kind):
    source_id = 12345
    return RawRecord(
        source="Департамент предпринимательства и инновационного развития города Москвы",
        source_url=OFFICIAL, source_record_id=f"mos:order:{source_id}", title=title, text=text,
        published_at=NOW,
        metadata={
            "document_type": "support_program",
            "support_program": {
                "kind": kind, "card_id": source_id, "institution_id": INSTITUTION_ID,
                "card_url": f"{DOCUMENTS_API}/{source_id}?expand=attachments", "attachment_url": OFFICIAL,
                "number": number, "order_date": signed_on, "title": title,
                "applies_to": list(amendment_targets(title)),
            },
            "provenance": {
                "pdf_sha256": "1" * 64, "card_sha256": "2" * 64,
                "text_sha256": hashlib.sha256(text.strip().encode("utf-8")).hexdigest(),
            },
        },
    )


def amendment(text=AMENDMENT):
    return official_record(text, AMENDMENT_TITLE, number="П-18-12-124/26", signed_on="2026-11-18", kind="amendment")


def test_official_card_supplies_raster_only_order_number_and_date():
    title = "Приказ Департамента от 6 ноября 2026 г. № П-18-12-123/26"
    text = "_____ № _____\n" + ORDER[ORDER.index("О проведении"):].rstrip()
    original = official_record(text, title, number="П-18-12-123/26", signed_on="2026-11-06", kind="selection")
    result = extract_support_program(original)
    assert (result.order_number, result.order_date) == ("П-18-12-123/26", date(2026, 11, 6))
    assert all(item.matches(original.source_url, original.text) for item in result.evidence)


@pytest.mark.parametrize("text", [ORDER.replace("123/26", "321/26"), ORDER.replace("06.11.2026", "05.11.2026")])
def test_official_card_conflicting_with_printed_order_is_rejected(text):
    title = "Приказ Департамента от 6 ноября 2026 г. № П-18-12-123/26"
    original = official_record(text, title, number="П-18-12-123/26", signed_on="2026-11-06", kind="selection")
    with pytest.raises(UnsupportedSupportProgram, match="расходятся"):
        extract_support_program(original)


def test_amendment_only_affects_the_target_clause():
    change = amendment()
    assert assess_support_amendment(change, "П-18-12-123/26")[0] == "no_change"
    assert assess_support_amendment(change, "П-18-12-125/26")[0] == "requires_review"
    with pytest.raises(UnsupportedSupportProgram, match="не ссылается"):
        verify_support_amendment_reference(change, "П-18-12-009/26")


@pytest.mark.parametrize("text", [
    f"{AMENDMENT}\n2.2. Изложить срок приёма заявок в новой редакции.",
    AMENDMENT.replace("Пункт 1.4", "Пункт 1.1"),
    AMENDMENT + AMENDMENT_TO_SELECTION.replace("Пункт 1.4", "Пункт 1.1"),
])
def test_unknown_amendment_requires_review(text):
    assert assess_support_amendment(amendment(text), "П-18-12-123/26")[0] == "requires_review"


@pytest.mark.parametrize("overrides", [
    {"card_url": "https://example.org"},
    {"attachment_url": "https://www.mos.ru/upload/documents/files/demo/different.pdf"},
    {"applies_to": ["П-18-12-009/26"]},
    {"institution_id": 1},
])
def test_mismatched_official_card_does_not_authorize_an_amendment(overrides):
    change = amendment()
    change.metadata["support_program"].update(overrides)
    with pytest.raises(UnsupportedSupportProgram):
        verify_support_amendment_reference(change, "П-18-12-123/26")
