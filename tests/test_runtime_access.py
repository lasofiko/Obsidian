from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend import main, recommendation_managers


API_KEY = "s" * 43
ADMIN_KEY = "a" * 43
MANAGER_KEY = "m" * 43
SERVICE_HEADERS = {"X-FactScope-Key": API_KEY}


def configure(monkeypatch, mode, database="factscope_live"):
    monkeypatch.setenv("FACTSCOPE_MODE", mode)
    monkeypatch.setenv("PGDATABASE", database)
    monkeypatch.setenv("FACTSCOPE_API_KEY", API_KEY)


def test_production_requires_configured_service_key(monkeypatch):
    configure(monkeypatch, "production")
    monkeypatch.delenv("FACTSCOPE_API_KEY")
    with pytest.raises(RuntimeError, match="FACTSCOPE_API_KEY"):
        main.create_app()


def test_production_requires_service_key_for_data(monkeypatch):
    configure(monkeypatch, "production")
    with TestClient(main.create_app()) as client:
        endpoint = "/api/trigger-catalog"
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint, headers={"X-FactScope-Key": "invalid"}).status_code == 401
        result = client.get(endpoint, headers=SERVICE_HEADERS)
        assert result.status_code == 200
        assert result.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("mode,database", [("production", "factscope_live"), ("demo", "factscope_demo")])
def test_service_and_manager_keys_do_not_grant_operational_access(monkeypatch, mode, database):
    configure(monkeypatch, mode, database)
    monkeypatch.setattr(main, "validate_demo_database", lambda: None, raising=False)
    monkeypatch.setattr(recommendation_managers, "find_manager", lambda _: {"can_moderate": False})
    with TestClient(main.create_app()) as client:
        assert client.post("/api/pipeline/run", headers=SERVICE_HEADERS).status_code == 401
        headers = {**SERVICE_HEADERS, "Authorization": f"Bearer {MANAGER_KEY}"}
        assert client.post("/api/pipeline/run", headers=headers).status_code == 403
        assert client.get("/candidates", headers=headers).status_code == 403


def test_admin_can_run_existing_queue(monkeypatch):
    from backend.api import mvp

    configure(monkeypatch, "production")
    monkeypatch.setattr(recommendation_managers, "find_manager", lambda _: {"can_moderate": True})
    headers = {**SERVICE_HEADERS, "Authorization": f"Bearer {ADMIN_KEY}"}
    with patch.object(mvp, "process_queue", return_value={"state": "busy"}):
        with TestClient(main.create_app()) as client:
            assert client.post("/api/pipeline/run", headers=headers).json() == {"state": "busy"}


def test_candidate_explanation_requires_admin_in_production(monkeypatch):
    configure(monkeypatch, "production")
    with TestClient(main.create_app()) as client:
        response = client.post("/api/assistant/explain", headers=SERVICE_HEADERS,
                               json={"kind": "candidate", "reference": "a" * 64, "question": "Какие подтверждения?",
                                     "document_id": "test-doc", "source_name": "Test Source"})
        assert response.status_code == 401


def test_public_visitor_cannot_use_contact_collector_in_production(monkeypatch):
    from backend.api import mvp

    configure(monkeypatch, "production")
    with patch.object(mvp, "collect_contacts") as collect:
        with TestClient(main.create_app()) as client:
            assert client.get("/api/companies/6163219921/contacts", headers=SERVICE_HEADERS).status_code == 401
            assert client.get("/api/admin/session", headers=SERVICE_HEADERS).status_code == 401
        collect.assert_not_called()


def test_public_assistant_does_not_call_paid_model(monkeypatch):
    from backend.api import assistant
    from shared.card_assistant import Explanation

    configure(monkeypatch, "production")
    with patch.object(assistant.intent_model, "resolve") as resolve, \
            patch.object(assistant, "explain_request", return_value=Explanation(answer="Ответ", mode="card")):
        with TestClient(main.create_app()) as client:
            response = client.post("/api/assistant/explain", headers=SERVICE_HEADERS,
                                   json={"kind": "overview", "question": "Расскажите что-нибудь"})
            assert response.status_code == 200
            assert response.json()["model_used"] is False
        resolve.assert_not_called()


def test_demo_api_is_disabled_before_database_access(monkeypatch):
    configure(monkeypatch, "local")
    with TestClient(main.create_app()) as client:
        assert client.get("/api/demo/materials").status_code == 404


@pytest.mark.parametrize("mode,database", [("demo", "factscope_live"), ("production", "factscope_test")])
def test_cross_mode_database_configuration_is_rejected(monkeypatch, mode, database):
    configure(monkeypatch, mode, database)
    with pytest.raises(RuntimeError, match="PGDATABASE"):
        main.create_app()


def test_demo_import_requires_explicit_mode_before_reading_input(monkeypatch):
    from backend.demo_dataset import import_demo

    configure(monkeypatch, "local", "factscope_demo")
    with pytest.raises(RuntimeError, match="FACTSCOPE_MODE"):
        import_demo("missing-demo.zip")


def test_frontend_keeps_service_key_on_fixed_api_origin(monkeypatch):
    from frontend.data_provider import load_pipeline_status

    configure(monkeypatch, "production")
    monkeypatch.setenv("API_URL", "http://api:8000")
    with patch("frontend.data_provider.requests.get") as get:
        get.return_value.json.return_value = None
        assert load_pipeline_status() is None
    get.assert_called_once_with("http://api:8000/api/pipeline/status", timeout=8, allow_redirects=False,
                                headers=SERVICE_HEADERS)


def test_legacy_named_production_database_keeps_api_authentication(monkeypatch):
    configure(monkeypatch, "production", "factscope_demo")
    with TestClient(main.create_app()) as client:
        assert client.get("/api/trigger-catalog").status_code == 401
        assert client.get("/api/trigger-catalog", headers=SERVICE_HEADERS).status_code == 200
        assert client.get("/api/demo/materials", headers=SERVICE_HEADERS).status_code == 404


def test_demo_process_refuses_database_with_full_registry(monkeypatch):
    configure(monkeypatch, "demo", "factscope_demo")
    with patch("backend.repositories.registry.engine.connect") as connect:
        conn = connect.return_value.__enter__.return_value
        conn.scalar.side_effect = ["factscope_demo", True]
        with pytest.raises(RuntimeError, match="полным снимком"), TestClient(main.create_app()):
            pytest.fail("Demo API served a production registry")
