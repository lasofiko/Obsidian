"""Производственный вызов экстрактора из worker и ручного прохода."""
import os
import re
from functools import partial

from backend.database.events import active_cancellation_targets
from backend.models.contracts import Candidate
from backend.repositories.ml_registry import PostgresRegistry
from ml.classifier import EVENT_TYPE, ClassificationError, classify_protocol
from ml.extractor import extract_candidate
from ml.llm_adapter import GatewayError, GatewayUnavailable, DocumentTooLong
from ml.validator import CancellationTarget


class ModelRateLimited(RuntimeError):
    """The shared gateway is saturated; leave the queue pending."""

    def __init__(self, message, *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class ModelUnavailable(RuntimeError):
    """Retry this document in a later run."""


class ModelGatewayUnavailable(ModelUnavailable):
    """The gateway is unavailable for all remaining documents in this pass."""


class ModelDeferred(RuntimeError):
    """This document needs the model after an earlier gateway failure."""


def _classify(text):
    if os.getenv("TENDER_LOCAL_ONLY") == "1":
        raise ModelUnavailable("Формат требует внешней модели. Документ сохранён в очереди.")
    try:
        return classify_protocol(text)
    except DocumentTooLong:
        raise  # Permanent input limitation; the extractor records an unverified candidate.
    except ClassificationError as exc:
        if isinstance(exc, GatewayError) and exc.status == 429:
            raise ModelRateLimited("API модели вернул HTTP 429", retry_after=exc.retry_after) from exc
        if isinstance(exc, GatewayUnavailable) or isinstance(exc, GatewayError) and (
            exc.status in {401, 402, 403, 404, 408} or 500 <= exc.status < 600
        ):
            raise ModelGatewayUnavailable("Шлюз модели недоступен; остальные документы ждут следующего прохода") from exc
        # Очередь повторит обработку при сбое модели или её конфигурации.
        if isinstance(exc, GatewayError):
            raise ModelUnavailable(f"Сбой шлюза модели (HTTP {exc.status})") from exc
        raise ModelUnavailable("Модель недоступна или вернула некорректный ответ. Проверьте настройки шлюза.") from exc


def _original_protocol(document, kind):
    protocol = getattr(document, "metadata", {}).get("protocol")
    published_at = getattr(document, "published_at", None)
    if not isinstance(protocol, dict) or protocol.get("kind") != kind or not published_at:
        return None
    if (protocol.get("representation") not in ("pdf", "docx")
            or kind == "cancellation" and document.source.url.host not in ("tender.lot-online.ru", "zakupki.gov.ru")):
        return None
    purchase_number = protocol.get("purchase_number")
    if not isinstance(purchase_number, str) or not re.fullmatch(r"(?:[0-9]{11}|[0-9]{19})", purchase_number):
        return None
    return protocol


def _extract_active_cancellation(document):
    protocol = _original_protocol(document, "cancellation")
    if protocol is None:
        return None
    purchase_number = protocol["purchase_number"]
    targets = active_cancellation_targets(purchase_number, document.published_at)
    match = None
    for lot, protocol_number, revision in targets:
        target = CancellationTarget(purchase_number, lot, protocol_number, revision, revision + 1)
        candidate = extract_candidate(document, cancellation_target=target)
        if len(targets) == 1:
            return candidate
        if candidate.status != "cancelled":
            continue
        # Equivalent copies of the final protocol produce the same cancellation.
        if match is not None and candidate != match:
            return Candidate(status="unverified", reason="Отмена относится к нескольким опубликованным решениям")
        match = candidate
    return match


def cancellation_target_for_final(document, candidate):
    if candidate.status != "verified" or candidate.event_type != EVENT_TYPE:
        return None
    protocol = _original_protocol(document, "final")
    if protocol is None:
        return None
    purchase_number = protocol["purchase_number"]
    protocol_number = protocol.get("protocol_number")
    key_prefix = f"eis:{purchase_number}:"
    if not isinstance(protocol_number, str) or not protocol_number.strip() or not candidate.event_key.startswith(key_prefix):
        return None
    lot = candidate.event_key.removeprefix(key_prefix)
    if lot:
        return CancellationTarget(purchase_number, lot, protocol_number, candidate.revision, candidate.revision + 1)
    return None


def extract_cancellation_for_final(document, target):
    if _original_protocol(document, "cancellation") is not None:
        candidate = extract_candidate(document, cancellation_target=target)
        if candidate.status == "cancelled":
            return candidate
    return None


def extract_registered(document, *, classify=_classify):
    cancellation = _extract_active_cancellation(document)
    if cancellation is not None:
        return cancellation
    return extract_candidate(document, registry=PostgresRegistry(), classify=classify)


def registered_extractor_for_pass(*, deferred=False):

    def classify_if_available(text):
        nonlocal deferred
        if deferred:
            raise ModelDeferred
        try:
            return _classify(text)
        except (ModelRateLimited, ModelGatewayUnavailable):
            deferred = True
            raise

    return partial(extract_registered, classify=classify_if_available)
