from datetime import date

import pytest

from backend.history_checks import historical_rejection
from backend.models.contracts import Candidate
from ml.test_extractor import COMPANY, IDENTITY, INN, OTHER, PURCHASE, SCOPE, TEXT, WINNER
from shared.contracts import LocatedEvidence, RawRecord

OTHER_INN = "7800000002"
DAY = date(2020, 1, 15)


def published(record, event_type, *, evidence=None, key="signal:historical"):
    return Candidate(status="verified", event_key=key, event_type=event_type, event_date=DAY, inn=INN,
                     company_name=COMPANY, reason="Сохранённое решение", description=record.text,
                     evidence=evidence or record.text)


@pytest.mark.parametrize(("action", "rejection"), [
    ("не модернизировала производство", True),
    ("модернизировала производство", False),
    ("не закупала новое оборудование, но модернизировала производство", False),
    ("модернизировала производство и не открывала филиалы", False),
])
def test_historical_news_rechecks_action_without_using_age(action, rejection):
    quote = f"{COMPANY}, ИНН {INN}, {DAY} {action}."
    record = RawRecord(source="Новости", source_url="https://example.test/news", source_record_id="news",
                       text=quote, metadata={
                           "document_type": "news_event",
                           "news_event": {
                               "event_type": "production_expansion", "stage": "completed", "scope": "company",
                               "company_name": COMPANY, "company_role": "main_company", "inn": INN,
                               "event_date": str(DAY), "description": quote, "evidence": quote,
                           },
                       })
    candidate = published(record, "production_expansion")
    assert bool(historical_rejection(candidate, record)) is rejection
    assert historical_rejection(candidate.model_copy(update={"inn": OTHER_INN}), record) is None


@pytest.mark.parametrize(("filing", "rejection"), [
    ("Заявление о банкротстве не подано.", True),
    ("Не подано заявление о банкротстве.", True),
    ("Заявление о банкротстве будет подано после проверки.", True),
    ("Подано заявление о банкротстве. Заявление отозвано.", True),
    ("Подано заявление о банкротстве, но это заявление отозвано.", True),
    ("Заявление о банкротстве отозвано. Впоследствии в суд подано заявление о банкротстве.", False),
    ("Заявление о банкротстве не подано первым кредитором. Второй кредитор подал заявление о банкротстве.", False),
    ("Подано заявление о банкротстве. Заявление отозвано. Подано заявление о банкротстве.", False),
    ("Подано заявление о банкротстве. Заявление не отозвано.", False),
    ("Подано заявление о банкротстве. В случае принятия заявления суд уведомит должника.", False),
    ("Подано заявление о банкротстве. Ходатайство не подано.", False),
    ("Заявление о банкротстве принято.", False),
])
def test_historical_bankruptcy_requires_evidence_of_false_risk(filing, rejection):
    quote = f"Должник: {COMPANY}, ИНН {INN}, {DAY}. {filing}"
    record = RawRecord(source="ЕФРСБ", source_url="https://fedresurs.ru/message/test",
                       source_record_id="filing", text=quote, metadata={
                           "document_type": "structured_signal",
                           "signal": {"kind": "bankruptcy_filing", "company_name": COMPANY, "inn": INN,
                                      "event_date": str(DAY), "evidence": quote},
                       })
    assert bool(historical_rejection(published(record, "bankruptcy_filing"), record)) is rejection


@pytest.mark.parametrize(("decision", "other", "rejection"), [
    (WINNER, f"Заявка 43: {COMPANY}, ИНН {OTHER_INN}.", "одноимённые участники"),
    (WINNER, f"Лот №5.\nЗаявка 43: {COMPANY}, ИНН {OTHER_INN}.\nЛот №4.", None),
    ("Комиссия решила признать победителем участника №42.", f"Заявка 43: {COMPANY}, ИНН {OTHER_INN}.", None),
    (f"Комиссия решила признать победителем {COMPANY}, ИНН {OTHER_INN}.", OTHER, "в решении комиссии"),
])
def test_historical_tender_rechecks_saved_proof(decision, other, rejection):
    record = RawRecord(source="Протокол", source_url="https://example.test/tender", source_record_id="tender",
                       text=TEXT.replace(OTHER, other).replace(WINNER, decision))
    candidate = published(record, "construction_tender_won", evidence=decision, key=f"eis:{PURCHASE}:4")
    candidate.evidence_items = [
        LocatedEvidence.from_text(kind, quote, record.source_url, record.text)
        for kind, quote in [("decision", decision), ("identity", IDENTITY), ("scope", SCOPE)]
    ]
    result = historical_rejection(candidate, record)
    if rejection:
        assert rejection in result
    else:
        assert result is None
    if decision == WINNER:
        # A legacy card without a saved identity or scope needs manual review.
        assert historical_rejection(candidate.model_copy(update={"evidence_items": []}), record) is None


@pytest.mark.parametrize(("winner_lot", "rejection"), [("4", True), ("5", False)])
def test_historical_tender_metadata_inn_must_be_for_published_lot(winner_lot, rejection):
    record = RawRecord(source="Протокол", source_url="https://example.test/tender", source_record_id="tender",
                       text=TEXT, metadata={"protocol": {
                           "kind": "final", "purchase_number": PURCHASE,
                           "participants": [{"role": "winner", "inn": OTHER_INN, "lot_number": winner_lot}],
                       }})
    candidate = published(record, "construction_tender_won", evidence=WINNER, key=f"eis:{PURCHASE}:4")
    assert bool(historical_rejection(candidate, record)) is rejection


def test_historical_tender_rejects_identity_from_customer_not_winner():
    text = TEXT.replace(IDENTITY, f"Заказчик: {COMPANY}, ИНН {INN}.")
    record = RawRecord(source="Протокол", source_url="https://example.test/tender", source_record_id="tender",
                       text=text)
    candidate = published(record, "construction_tender_won", evidence=WINNER, key=f"eis:{PURCHASE}:4")
    candidate.evidence_items = [
        LocatedEvidence.from_text(kind, quote, record.source_url, record.text)
        for kind, quote in [("decision", WINNER), ("identity", f"{COMPANY}, ИНН {INN}"), ("scope", SCOPE)]
    ]
    assert "реквизитах" in historical_rejection(candidate, record)
