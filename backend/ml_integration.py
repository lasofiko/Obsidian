"""Производственный вызов экстрактора из worker и ручного прохода."""
from backend.repositories.ml_registry import PostgresRegistry
from ml.classifier import ClassificationError, classify_protocol
from ml.extractor import extract_candidate


def _classify(text):
    try:
        return classify_protocol(text)
    except ClassificationError as exc:
        # Очередь повторит обработку при сбое модели или её конфигурации.
        raise RuntimeError(str(exc)) from exc


def extract_registered(document):
    return extract_candidate(document, registry=PostgresRegistry(), classify=_classify)
