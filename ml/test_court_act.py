from datetime import date

import pytest

from backend.models.contracts import RawDocument
from ml.court_act import extract_court_act
from ml.entity_resolver import RegistryCompany, RegistryIndex


@pytest.mark.parametrize("header", [
    "20 марта 2026 года                   Дело № А40-99999/2026",
    "Дело № А40-99999/2026\nг. Кострома          20 марта 2026 года",
    "Дело № А40-99999/2026                  20 марта 2026 года",
])
def test_extracts_the_decision_date_from_the_case_heading(header):
    text = f"""АРБИТРАЖНЫЙ СУД
Именем Российской Федерации
РЕШЕНИЕ
{header}
Суд установил обстоятельства спора.
РЕШИЛ:
Взыскать с ООО «Должник» (ИНН 7700000009) в пользу ООО «Кредитор»
основной долг в размере 1 000 рублей."""
    document = RawDocument(document_id="date-layout", source={"name": "Тест", "url": "https://kad.arbitr.ru/example.pdf"},
                           text=text)
    registry = RegistryIndex([RegistryCompany("7700000009", "ООО «Должник»")])
    candidate = extract_court_act(document, registry=registry, lookup=None, raise_on_dependency_error=True)
    assert (candidate.status, candidate.event_date) == ("verified", date(2026, 3, 20))
    proof = next(item for item in candidate.evidence_items if item.kind == "date")
    assert "20 марта 2026" in proof.quote and "А40-99999/2026" in proof.quote
    assert proof.matches(document.source.url, document.text)


APPEAL = """ДЕВЯТЫЙ АРБИТРАЖНЫЙ АПЕЛЛЯЦИОННЫЙ СУД
ПОСТАНОВЛЕНИЕ
г. Москва Дело № А40-99999/25
22 апреля 2026 года
Рассмотрев апелляционную жалобу ООО «Должник» на решение от 20.02.2026,
по иску ООО «Кредитор» (ИНН 7800000002) к ООО «Должник» (ИНН 7700000009) о взыскании,
УСТАНОВИЛ:
Решением суда от 20.02.2026 требования ООО «Кредитор» (далее — истец) о взыскании с ООО «Должник» (далее — ответчик) задолженности в размере 1 000 рублей — удовлетворены.
ПОСТАНОВИЛ:
Решение Арбитражного суда города Москвы от 20.02.2026 по делу № А40-99999/2025
оставить без изменения, апелляционную жалобу — без удовлетворения.
Судья И. И. Иванов"""


def _extract_appeal(text):
    document = RawDocument(document_id="appeal", source={"name": "Тест", "url": "https://kad.arbitr.ru/example.pdf"},
                           text=text)
    companies = RegistryIndex([RegistryCompany("7700000009", "ООО «Должник»")])
    return document, extract_court_act(document, registry=companies, lookup=None, raise_on_dependency_error=True)


def test_confirming_appeal_preserves_the_base_case_and_dates():
    document, candidate = _extract_appeal(APPEAL)
    assert (candidate.status, candidate.event_key, candidate.event_date, candidate.revision) == (
        "verified", "court:А40-99999/2025:2026-02-20:7700000009", date(2026, 2, 20), 2,
    )
    assert "Апелляция от 22.04.2026" in candidate.description
    assert "оставить без изменения" in candidate.evidence
    assert any("задолженности в размере" in item.quote for item in candidate.evidence_items)
    assert all(item.matches(document.source.url, document.text) for item in candidate.evidence_items)


@pytest.mark.parametrize(("before", "after"), [
    ("оставить без изменения", "отменить"),
    ("оставить без изменения", "оставить без изменения в остальной части"),
    ("без удовлетворения.", "без удовлетворения. В остальной части решение изменить."),
    ("А40-99999/2025", "А40-99999/2026"),
    ("(ИНН 7700000009)", "(ИНН 7700000009, ИНН 7800000002)"),
    ("(ИНН 7800000002)", "(ИНН 7700000009)"),
    ("с ООО «Должник»", "с ООО «Кредитор»"),
    ("(далее — ответчик)", "(ИНН 7800000002)"),
    ("— удовлетворены.", "— удовлетворены частично."),
    ("— удовлетворены.", ", процентов за пользование чужими денежными средствами отказано. Иные требования — удовлетворены."),
    ("задолженности в размере", "неустойки в размере"),
    ("задолженности в размере 1 000", "задолженности в размере 0"),
])
def test_appeal_requires_a_single_confirmed_debt(before, after):
    _, candidate = _extract_appeal(APPEAL.replace(before, after))
    assert candidate.status == "unverified"
    assert candidate.event_key is None
