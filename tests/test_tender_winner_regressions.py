from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend import ml_integration
from backend.main import app
from backend.processing import process_queue
from backend.repositories.registry import import_companies
from ml.test_extractor import COMPANY, IDENTITY, INN, OTHER, PURCHASE, TEXT, WINNER, facts
from shared.contracts import Company, RawRecord
from test_backend import isolated_db


OTHER_INN = "7800000002"
OTHER_IDENTITY = f"Заявка 43: {COMPANY}, ИНН {OTHER_INN}."
INN_DECISION = f"Комиссия решила признать победителем {COMPANY}, ИНН {INN}."


@pytest.fixture
def winner_api(isolated_db, monkeypatch):
    import_companies([
        Company(inn=INN, name=COMPANY, region="Москва", main_okved="41.20", as_of="2026-11-10"),
        Company(inn=OTHER_INN, name=COMPANY, region="Санкт-Петербург", main_okved="41.20", as_of="2026-11-10"),
    ], control_dataset=True)
    monkeypatch.delenv("TENDER_LOCAL_ONLY", raising=False)
    return TestClient(app)


@pytest.mark.parametrize(("evidence", "other_identity", "model_inn", "expected_inn"), [
    (WINNER, OTHER_IDENTITY, INN, None),
    (WINNER, OTHER_IDENTITY, OTHER_INN, None),
    (WINNER, OTHER_IDENTITY.replace("ООО «", "ООО«").rstrip("."), INN, None),
    (WINNER, f"Лот №5.\n{OTHER_IDENTITY}\nЛот №4.", INN, INN),
    (INN_DECISION, OTHER_IDENTITY, INN, INN),
    (INN_DECISION, OTHER_IDENTITY, OTHER_INN, None),
    ("Комиссия решила признать победителем участника №42.", OTHER_IDENTITY, INN, INN),
], ids=["ambiguous-first", "ambiguous-second", "pdf-spacing", "other-lot", "explicit-inn", "wrong-inn", "winning-bid"])
def test_same_name_participants_require_unambiguous_decision(
    winner_api, monkeypatch, evidence, other_identity, model_inn, expected_inn,
):
    document = RawRecord(
        source="Тестовый протокол", source_url="https://example.test/tender/original.pdf",
        source_record_id="same-name-participants", text=TEXT.replace(OTHER, other_identity).replace(WINNER, evidence),
    )
    classify = Mock(return_value=facts(
        evidence=evidence, inn=model_inn, identity_evidence=IDENTITY if model_inn == INN else OTHER_IDENTITY,
    ))
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)

    run = process_queue(collect=lambda: [document])
    assert (run["state"], run["processed"], run["published"]) == ("finished", 1, int(expected_inn is not None))
    classify.assert_called_once_with(document.text)
    result, = winner_api.get("/candidates").json()
    events = winner_api.get("/events").json()
    notices = winner_api.get("/notifications").json()
    if expected_inn:
        assert result["candidate"]["status"] == "verified"
        card, = events
        assert card["inn"] == expected_inn
        assert [trigger["rule_id"] for trigger in card["triggers"]] == ["tender_winner_credit"]
        notice, = notices
        assert notice["kind"] == "published"
        assert notice["payload"]["evidence"][0]["quote"] == evidence
    else:
        assert result["candidate"]["status"] == "unverified"
        if evidence == WINNER:
            assert "одноимённые участники" in result["candidate"]["reason"]
        assert events == notices == []


@pytest.mark.parametrize(("evidence", "source_inn", "expected_reason"), [
    (WINNER, INN, None),
    (WINNER, OTHER_INN, "противоречит metadata.protocol"),
    (INN_DECISION.replace(INN, OTHER_INN), None, "ИНН из решения не совпадает"),
], ids=["matching-metadata", "conflicting-metadata", "explicit-inn-missing-from-facts"])
def test_inn_resolved_by_registry_must_agree_with_protocol(winner_api, monkeypatch, evidence, source_inn, expected_reason):
    identity = f"{COMPANY}, регион регистрации: Москва, ОКВЭД 41.20."
    metadata = (
        {"protocol": {
            "kind": "final", "purchase_number": PURCHASE,
            "participants": [{"role": "winner", "inn": source_inn, "name": COMPANY, "lot_number": "4"}],
        }} if source_inn else {}
    )
    document = RawRecord(
        source="Тестовый протокол", source_url="https://example.test/tender/registry-inferred-inn.pdf",
        source_record_id="registry-inferred-inn", text=TEXT.replace(IDENTITY, identity).replace(WINNER, evidence),
        metadata=metadata,
    )
    classify = Mock(return_value=facts(
        evidence=evidence, inn=None, company_region="Москва", company_okved="41.20", identity_evidence=identity,
    ))
    monkeypatch.setattr(ml_integration, "classify_protocol", classify)

    run = process_queue(collect=lambda: [document])
    expected_publication = expected_reason is None
    assert (run["state"], run["processed"], run["published"]) == ("finished", 1, int(expected_publication))
    classify.assert_called_once_with(document.text)
    result, = winner_api.get("/candidates").json()
    events = winner_api.get("/events").json()
    notices = winner_api.get("/notifications").json()
    if expected_publication:
        assert result["candidate"]["status"] == "verified"
        assert result["candidate"]["inn"] == INN
        assert [card["inn"] for card in events] == [INN]
        assert [notice["kind"] for notice in notices] == ["published"]
    else:
        assert result["candidate"]["status"] == "unverified"
        assert expected_reason in result["candidate"]["reason"]
        assert events == notices == []
