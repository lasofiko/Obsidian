"""Производственный вызов экстрактора из worker и ручного прохода."""
import os

from backend.repositories.ml_registry import PostgresRegistry
from ml.classifier import ClassificationError, classify_protocol
from ml.extractor import extract_candidate
from ml.llm_adapter import GatewayError, DocumentTooLong


class ModelRateLimited(RuntimeError):
    """The shared gateway is saturated; leave the queue pending until next pass."""


class ModelUnavailable(RuntimeError):
    """Retry this document in a later run."""


def _classify(text):
    if os.getenv("TENDER_LOCAL_ONLY") == "1":
        raise ModelUnavailable("Формат требует внешней модели. Документ сохранён в очереди.")
    try:
        return classify_protocol(text)
    except DocumentTooLong:
        raise  # Permanent input limitation; the extractor records an unverified candidate.
    except ClassificationError as exc:
        if isinstance(exc, GatewayError) and exc.status == 429:
            raise ModelRateLimited("API модели вернул HTTP 429; обработка отложена до следующего прохода") from exc
        # Очередь повторит обработку при сбое модели или её конфигурации.
        if isinstance(exc, GatewayError):
            raise ModelUnavailable(f"Сбой шлюза модели (HTTP {exc.status})") from exc
        raise ModelUnavailable("Модель недоступна или вернула некорректный ответ. Проверьте настройки шлюза.") from exc


def extract_registered(document):
    return extract_candidate(document, registry=PostgresRegistry(), classify=_classify)
