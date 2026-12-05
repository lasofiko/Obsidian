"""Производственный вызов экстрактора из worker и ручного прохода."""
from backend.repositories.ml_registry import PostgresRegistry
from ml.classifier import ClassificationError, classify_protocol
from ml.extractor import extract_candidate
from ml.llm_adapter import GatewayError


class ModelRateLimited(RuntimeError):
    """The shared gateway is saturated; leave the queue pending until next pass."""


def _classify(text):
    try:
        return classify_protocol(text)
    except ClassificationError as exc:
        if isinstance(exc, GatewayError) and exc.status == 429:
            raise ModelRateLimited("API модели вернул HTTP 429; обработка отложена до следующего прохода") from exc
        # Очередь повторит обработку при сбое модели или её конфигурации.
        raise RuntimeError(str(exc)) from exc


def extract_registered(document):
    return extract_candidate(document, registry=PostgresRegistry(), classify=_classify)
