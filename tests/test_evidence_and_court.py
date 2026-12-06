import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.processing import legacy_document, process_queue
from backend.repositories.registry import import_companies
from ml.entity_resolver import RegistryCompany, RegistryIndex
from ml.extractor import extract_candidate
from ml.test_extractor import COMPANY, INN, RAD_TEXT
from ml.validator import CancellationTarget
from shared.contracts import Company, EventCandidate, LocatedEvidence, RawRecord
from test_backend import isolated_db
from legacy_court_fixture import seed_court_0011


DEBTOR = "ООО «Должник»"
DEBTOR_INN = "7700000009"
CREDITOR_INN = "7800000002"
COURT_TEXT = f"""АРБИТРАЖНЫЙ СУД
Именем Российской Федерации
Р Е Ш Е Н И Е
Дело № А40-99999/26-1-2
21 июля 2026 г.
Истец: ООО «Кредитор» (ИНН {CREDITOR_INN}).
К ответчику: {DEBTOR} (ОГРН: 1137700000010, ИНН: {DEBTOR_INN}).
Суд установил обстоятельства спора.
РЕШИЛ:
Взыскать с {DEBTOR} в пользу ООО «Кредитор» (ИНН {CREDITOR_INN})
задолженность в размере 1 000 рублей.
Взыскать с {DEBTOR} в доход бюджета государственную пошлину.
Решение может быть обжаловано."""


def court_record(text=COURT_TEXT, url="https://kad.arbitr.ru/example/court.pdf"):
    return RawRecord(source="Арбитражный суд", source_url=url, source_record_id="award",
                     text=text, metadata={"document_type": "court_act"})


def no_model(_):
    pytest.fail("Распознавание судебного акта не должно вызывать модель")


def test_court_resolves_debtor_from_defendant_row_and_preserves_quote_offsets():
    record = court_record()
    result = extract_candidate(
        legacy_document(record), classify=no_model,
        registry=RegistryIndex([RegistryCompany(DEBTOR_INN, DEBTOR), RegistryCompany(CREDITOR_INN, "ООО «Кредитор»")]),
    )
    assert (result.status, result.inn, result.event_key) == (
        "verified", DEBTOR_INN, f"court:А40-99999/2026:2026-07-21:{DEBTOR_INN}",
    )
    assert [item.kind for item in result.evidence_items] == ["decision", "identity", "date"]
    assert all(record.text[item.start:item.end] == item.quote for item in result.evidence_items)
    assert DEBTOR_INN in result.evidence_items[1].quote
    assert CREDITOR_INN not in result.evidence_items[1].quote


@pytest.mark.parametrize("record", [
    court_record(url="https://arbitr.ru.example.org/fake.pdf"),
    court_record(COURT_TEXT.split("РЕШИЛ:")[0] + "Истец просит взыскать задолженность."),
    court_record(COURT_TEXT.replace(f"Взыскать с {DEBTOR} в пользу", f"Отказать во взыскании с {DEBTOR} в пользу")),
    court_record(COURT_TEXT.replace(f"ИНН: {DEBTOR_INN}", "КПП: 770000000")),
    court_record(COURT_TEXT.replace(f"Взыскать с {DEBTOR} в пользу", f"Взыскать с {DEBTOR} (ИНН {CREDITOR_INN}) в пользу")),
    court_record(COURT_TEXT.replace("задолженность в размере", "государственную пошлину в размере")),
    court_record(COURT_TEXT.replace("задолженность в размере 1 000 рублей.",
                                    "расходы в размере 1 000 рублей.\nЗадолженность погашена.")),
    court_record(COURT_TEXT.replace("1 000 рублей", "0 рублей")),
    court_record(COURT_TEXT.replace(f"Взыскать с {DEBTOR} в доход", "Взыскать с второго ответчика в доход")),
], ids=["unofficial", "claim", "denial", "creditor-inn", "contradictory-inn", "fee-only",
        "nearby-mention", "zero-debt", "multiple-debtors"])
def test_court_rejects_unproven_debtor_or_award(record):
    result = extract_candidate(legacy_document(record), classify=no_model,
                               registry=RegistryIndex([RegistryCompany(DEBTOR_INN, DEBTOR)]))
    assert result.status == "unverified"
    assert result.inn is None


def test_verified_court_signal_reaches_bank_once(isolated_db):
    import_companies([Company(inn=DEBTOR_INN, name=DEBTOR, as_of="2026-12-05")], control_dataset=True)
    assert process_queue(lambda: [court_record()])["processed"] == 1
    client = TestClient(app)
    row, = client.get("/candidates").json()
    assert row["outcome"] == "published"
    assert row["candidate"]["status"] == "verified"
    assert row["candidate"]["event_type"] == "court_enforcement"
    assert row["candidate"]["inn"] == DEBTOR_INN
    event, = client.get("/events").json()
    trigger, = event["triggers"]
    assert (event["inn"], trigger["rule_id"], trigger["type"]) == (DEBTOR_INN, "court_debt_review", "risk")
    assert process_queue(lambda: [court_record()])["published"] == 0
    notice, = client.get("/notifications").json()
    assert (notice["kind"], notice["event_id"]) == ("published", event["event_id"])


@pytest.mark.parametrize("isolated_db", ["0011"], indirect=True)
def test_previously_diagnostic_court_act_enters_feed_after_upgrade(isolated_db):
    from alembic import command
    from alembic.config import Config
    from backend.ml_integration import extract_registered

    import_companies([Company(inn=DEBTOR_INN, name=DEBTOR, as_of="2026-12-05")], control_dataset=True)
    record = court_record()
    seed_court_0011(record, extract_registered(legacy_document(record), classify=no_model))
    client = TestClient(app)
    assert client.get("/candidates").json()[0]["outcome"] == "no_matching_rule"
    command.upgrade(Config("alembic.ini"), "head")
    assert process_queue(lambda: [])["published"] == 1
    assert process_queue(lambda: [])["published"] == 0
    notice, = client.get("/notifications").json()
    assert notice["kind"] == "published"


def test_unproven_court_risks_never_reach_bank(isolated_db):
    import_companies([Company(inn=DEBTOR_INN, name=DEBTOR, as_of="2026-12-05"),
                      Company(inn=CREDITOR_INN, name="ООО Кредитор", as_of="2026-12-05")],
                     control_dataset=True)
    claim = court_record(COURT_TEXT.split("РЕШИЛ:")[0] + "Истец просит взыскать задолженность.")
    conflict = court_record(COURT_TEXT.replace(f"Взыскать с {DEBTOR} в пользу",
                                               f"Взыскать с {DEBTOR} (ИНН {CREDITOR_INN}) в пользу"))
    conflict.source_record_id = "other-inn"
    run = process_queue(lambda: [claim, conflict])
    assert (run["processed"], run["published"], run["errors"]) == (2, 0, [])
    client = TestClient(app)
    assert [row["candidate"]["status"] for row in client.get("/candidates").json()] == ["unverified"] * 2
    assert client.get("/events").json() == client.get("/notifications").json() == []


def test_tender_card_and_notification_expose_the_same_located_evidence(isolated_db):
    import_companies([Company(inn=INN, name=COMPANY, as_of="2026-12-05")], control_dataset=True)
    record = RawRecord(source="РАД", source_url="https://tender.lot-online.ru/example/final",
                       source_record_id="rad-evidence", text=RAD_TEXT)
    assert process_queue(lambda: [record])["published"] == 1
    client = TestClient(app)
    card, = client.get("/api/selection").json()
    notice, = client.get("/notifications").json()
    evidence = card["evidence"]
    assert [item["kind"] for item in evidence] == ["decision", "identity", "scope", "date"]
    assert evidence == notice["payload"]["evidence"]
    assert all(record.text[item["start"]:item["end"]] == item["quote"] for item in evidence)


@pytest.mark.parametrize("valid_decision", [False, True])
def test_typed_candidate_requires_decision_evidence(isolated_db, valid_decision):
    import_companies([Company(inn=INN, name=COMPANY, as_of="2026-12-05")], control_dataset=True)
    record = RawRecord(source="Тест", source_url="https://example.test/tender", source_record_id="typed",
                       text="Комиссия признала победителя. ИНН победителя указан отдельно.")
    decision = "Комиссия признала победителя." if valid_decision else "Выдуманная цитата."
    identity = LocatedEvidence.from_text("identity", "ИНН победителя указан отдельно.", record.source_url, record.text)

    def extract(key, _record):
        return EventCandidate(raw_record_id=key, event_key="typed:1", event_type="construction_tender_won",
                              identification="matched", verification="verified", reason="Проверено",
                              description="Итог закупки", inn=INN, company_name=COMPANY,
                              evidence=[identity, LocatedEvidence(kind="decision", quote=decision,
                                                                  source_url=record.source_url,
                                                                  start=0, end=len(decision))])

    assert process_queue(lambda: [record], extract)["published"] == int(valid_decision)
    client = TestClient(app)
    candidate, = client.get("/candidates").json()
    if valid_decision:
        card, = client.get("/api/selection").json()
        assert card["evidence"][0]["quote"] == decision
    else:
        assert candidate["candidate"]["status"] == "unverified"
        assert client.get("/api/selection").json() == []


def test_cancellation_offset_points_to_verified_clause_after_quoted_request():
    purchase = "32400000001"
    quote = f"Комиссия решила отменить итоговый протокол № TEST-01 закупки № {purchase} по лоту №1."
    raw = RawRecord(source="РАД", source_url="https://tender.lot-online.ru/example/cancellation",
                    source_record_id="cancel", text=f"Просьба процитировать: «{quote}»\n\n{quote}",
                    metadata={"protocol": {"kind": "cancellation", "purchase_number": purchase}})
    result = extract_candidate(legacy_document(raw), cancellation_target=CancellationTarget(purchase, "1", "TEST-01", 1, 2))
    assert result.status == "cancelled"
    proof, = result.evidence_items
    assert proof.start == raw.text.rindex(quote)


def test_archived_html_procurement_card_does_not_call_classifier():
    raw = RawRecord(source="Региональная ЭТП", source_url="https://example.test/notice",
                    source_record_id="notice", text="Карточка закупки. Статус извещения: не состоялась.",
                    metadata={"card": {"purchase_number": "ИМЗ-2024-009268"}, "archive": {"format": "html"}})
    result = extract_candidate(legacy_document(raw), classify=no_model)
    assert result.status == "unverified"
    assert "Карточка закупки" in result.reason
