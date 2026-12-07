from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from frontend import data_provider, studio


STATUS = {
    "state": "degraded",
    "collected_documents": 12,
    "processed_documents": 7,
    "verified_events": 2,
    "pending_documents": 3,
    "last_run_finished_at": "2026-12-07T08:00:00Z",
    "last_successful_run_at": "2026-12-06T09:00:00Z",
    "sources": [{"name": "Закупки", "state": "degraded", "last_success_at": "2026-12-06T10:00:00Z",
                 "error": "private socket exception"}],
}


def test_data_status_uses_service_authentication():
    with patch.dict("os.environ", {"FACTSCOPE_API_KEY": "test-key", "API_URL": "http://example.test"}):
        with patch("frontend.data_provider.requests.get") as get:
            get.return_value.json.return_value = STATUS
            result = data_provider.load_data_status()
            get.assert_called_once_with("http://example.test/api/data-status",
                                        headers={data_provider.SERVICE_KEY_HEADER: "test-key"},
                                        allow_redirects=False, params=None, timeout=4)
    assert result.processed_documents == 7


def test_analytics_distinguishes_documents_events_and_failed_update(monkeypatch):
    monkeypatch.setattr(studio, "load_data_status", lambda: data_provider.DataStatus.model_validate(STATUS),
                        raising=False)
    app = AppTest.from_string("from frontend.studio import pipeline_summary\npipeline_summary(show_counts=True)").run()
    assert not app.exception
    labels = {metric.label: metric.value for metric in app.metric}
    assert labels == {"Принято к обработке": "12", "Обработано документов": "7", "Подтверждённые события": "2"}
    assert any("задерживаются" in warning.value for warning in app.warning)
    assert any("06.12.2026 12:00 мск" in caption.value for caption in app.caption)
    assert not any("07.12.2026 11:00 мск" in caption.value for caption in app.caption)
    assert any("Закупки · Есть задержки обновления · Последняя успешная загрузка 06.12.2026 13:00 мск"
               in item.value for item in app.text)
    assert not any("private socket exception" in item.value for item in app.text)


def test_unavailable_status_has_no_invented_counts(monkeypatch):
    def unavailable():
        raise data_provider.DataUnavailable("private database exception")

    monkeypatch.setattr(studio, "load_data_status", unavailable, raising=False)
    app = AppTest.from_string("from frontend.studio import pipeline_summary\npipeline_summary(show_counts=True)").run()
    assert not app.exception and not app.metric
    assert any("Статус обновления недоступен" in warning.value for warning in app.warning)
    assert not any("private database exception" in warning.value for warning in app.warning)


def test_linked_event_keeps_evidence_and_date():
    with patch("frontend.data_provider.requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "event_id": "document-1", "inn": "9900000001", "company_name": "Компания",
            "event_type": "construction_tender_won", "description": "Протокол о победе",
            "verification_status": "verified", "event_date": "2026-12-01",
            "sources": [{"name": "Протокол", "url": "https://example.test/protocol"}],
            "evidence": [{"quote": "Фрагмент протокола", "source_url": "https://example.test/protocol"}],
            "triggers": [{"type": "product", "rule_id": "test", "reason": "Основание"}],
        }
        event = data_provider.load_event("document-1")
    assert event["event_date"] == "2026-12-01"
    assert event["evidence"][0]["quote"] == "Фрагмент протокола"
