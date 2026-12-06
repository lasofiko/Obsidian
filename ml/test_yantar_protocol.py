from datetime import date
from unittest.mock import Mock

import pytest

from backend.models.contracts import RawDocument
from ml.classifier import TenderFacts
from ml.entity_resolver import RegistryCompany, RegistryIndex
from ml.extractor import extract_candidate


PURCHASE = "32400000001"
LOT = "СМР 7.12б"
NAME = 'ООО "СТРОЙМОНТАЖ"'
INN = "7700000009"
OTHER_INN = "7800000002"
HEADER = f"Протокол подведения итогов процедуры №{PURCHASE} от 05.12.2026г. стр. 1 из 1"
SUBJECT = f"4. Наименование процедуры и предмет договора лота: строительные работы Лот № {LOT}."
ROW = (
    '450667\nОБЩЕСТВО С ОГРАНИЧЕННОЙ\nОТВЕТСТВЕННОСТЬЮ "СТРОЙМОНТАЖ",\n'
    f"650000, ОБЛ КЕМЕРОВСКАЯ, Г КЕМЕРОВО, УЛ СОВЕТСКАЯ, ДОМ 17, ИНН\n{INN}, КПП 770001001."
)
OTHER_ROW = f'450668\nООО "СОСЕД", 190000, Г САНКТ-ПЕТЕРБУРГ, УЛ СОВЕТСКАЯ, ДОМ 15, ИНН {OTHER_INN}.'
AWARD = (
    f"8. В результате подведения итогов признать Победителем/наилучшим предложение участника запроса "
    f"предложений на выполнение строительных работ Лот № {LOT}, набравшее наибольшее количество "
    f"баллов (9,5 балла) — {NAME} и заключить договор."
)
DOCUMENT = "\n".join((HEADER, SUBJECT, "5. Результаты рассмотрения заявок:", OTHER_ROW, ROW,
                     "6. Ранжирование заявок:", ROW, AWARD, "9. Протокол будет опубликован."))


def extract(text=DOCUMENT, *, registry=None, model=None, host="rosseti-yantar.ru"):
    document = RawDocument(document_id="generated-protocol", source={
        "name": "Россети Янтарь", "url": f"https://{host}/upload/protocol.pdf",
    }, text=text)
    if model is None:
        model = Mock(side_effect=AssertionError("Не ожидался вызов LLM"))
    if registry is None:
        registry = RegistryIndex([RegistryCompany(INN, NAME)])
    return extract_candidate(document, registry=registry, classify=model)


def test_extracts_scored_decision_and_identifies_winner_from_participant_records():
    candidate = extract()
    assert (candidate.status, candidate.inn, candidate.event_key, candidate.event_date) == (
        "verified", INN, f"eis:{PURCHASE}:{LOT.casefold()}", date(2026, 12, 5),
    )
    assert candidate.evidence == AWARD.rstrip(".")
    assert INN in candidate.evidence_items[1].quote
    assert all(DOCUMENT[item.start:item.end] == item.quote for item in candidate.evidence_items)
    missing = extract(registry=RegistryIndex(()))
    assert (missing.status, missing.inn, missing.event_key) == ("unverified", INN, candidate.event_key)
    assert "ИНН победителя отсутствует" in missing.reason


@pytest.mark.parametrize("text", [
    DOCUMENT.replace(f"ДОМ 17, ИНН\n{INN}", f"ДОМ 17, Заказчик: ИНН\n{INN}"),
    DOCUMENT.replace(ROW, ROW.replace(INN, OTHER_INN), 1),
    DOCUMENT.replace(ROW, f"{ROW}\nИНН {OTHER_INN}.", 1),
    DOCUMENT.replace(OTHER_ROW, OTHER_ROW.replace("450668", "450667")),
    DOCUMENT.replace(AWARD, AWARD.replace(LOT, "СМР 7.13б")),
    DOCUMENT.replace(AWARD, AWARD.replace(f"{NAME} и заключить договор", f"уведомить {NAME}")),
    DOCUMENT.replace(SUBJECT, f"Проект итогового протокола\n{SUBJECT}"),
    DOCUMENT + "\nПобедитель не определён.",
], ids=["inn-from-customer", "different-inn", "two-inns", "different-company", "different-lot", "notification",
        "draft", "contradictory-award"])
def test_template_without_unambiguous_award_remains_unverified(text):
    candidate = extract(text)
    assert candidate.status == "unverified"
    assert candidate.inn is None


def test_template_on_another_host_does_not_use_local_extractor():
    model = Mock(return_value=TenderFacts(outcome="uncertain"))
    assert extract(model=model, host="rosseti-yantar.ru.example.org").status == "unverified"
    model.assert_called_once_with(DOCUMENT)
