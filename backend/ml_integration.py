"""Производственный вызов экстрактора из worker и ручного прохода."""
import os
import re
from functools import partial

from backend.database.events import active_cancellation_target
from backend.repositories.ml_registry import PostgresRegistry
from ml.classifier import ClassificationError, classify_protocol
from ml.extractor import extract_candidate
from ml.llm_adapter import GatewayError, DocumentTooLong
from ml.validator import CancellationTarget


class ModelRateLimited(RuntimeError):
    """The shared gateway is saturated; leave the queue pending until next pass."""


class ModelUnavailable(RuntimeError):
    """Retry this document in a later run."""


class ModelDeferred(RuntimeError):
    """This document needs the model after an earlier request was rate-limited."""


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


def _cancellation_target(document):
    protocol = getattr(document, "metadata", {}).get("protocol")
    published_at = getattr(document, "published_at", None)
    if not isinstance(protocol, dict) or protocol.get("kind") != "cancellation" or not published_at:
        return None
    if (protocol.get("representation") not in ("pdf", "docx")
            or document.source.url.host not in ("tender.lot-online.ru", "zakupki.gov.ru")):
        return None
    purchase_number = protocol.get("purchase_number")
    if not isinstance(purchase_number, str) or not re.fullmatch(r"(?:[0-9]{11}|[0-9]{19})", purchase_number):
        return None
    previous = active_cancellation_target(purchase_number, published_at)
    if previous:
        lot, protocol_number, revision = previous
        return CancellationTarget(purchase_number, lot, protocol_number, revision, revision + 1)
    return None


def extract_registered(document, *, classify=_classify):
    return extract_candidate(document, registry=PostgresRegistry(), classify=classify,
                             cancellation_target=_cancellation_target(document))


def registered_extractor_for_pass():
    rate_limited = False

    def classify_if_available(text):
        nonlocal rate_limited
        if rate_limited:
            raise ModelDeferred
        try:
            return _classify(text)
        except ModelRateLimited:
            rate_limited = True
            raise

    return partial(extract_registered, classify=classify_if_available)
