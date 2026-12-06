import pytest

from backend import ml_integration
from ml.llm_adapter import GatewayUnavailable
from ml.test_extractor import document


def test_gateway_outage_defers_remaining_model_calls_for_this_pass(monkeypatch):
    calls = []

    def unavailable(text):
        calls.append(text)
        raise GatewayUnavailable("gateway offline")

    monkeypatch.setenv("TENDER_LOCAL_ONLY", "0")
    monkeypatch.setattr(ml_integration, "classify_protocol", unavailable)
    extract = ml_integration.registered_extractor_for_pass()
    with pytest.raises(ml_integration.ModelUnavailable):
        extract(document())
    with pytest.raises(ml_integration.ModelDeferred):
        extract(document())
    assert len(calls) == 1
    # A subsequent scheduler pass may try the gateway again.
    with pytest.raises(ml_integration.ModelUnavailable):
        ml_integration.registered_extractor_for_pass()(document())
    assert len(calls) == 2
