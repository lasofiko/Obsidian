"""Один проход worker. Функции интеграции можно передать явно для теста."""
import hashlib
import logging

from pydantic import ValidationError

from backend.models.contracts import Candidate, RawDocument
from backend.models.event import Event
from backend.rules import load_rules, triggers_for

logger = logging.getLogger(__name__)


def event_id_for(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def build_event(document, candidate, rules):
    triggers = triggers_for(candidate, rules)
    if candidate.status != "verified" or not triggers:
        return None
    return Event(event_id=event_id_for(candidate.event_key), inn=candidate.inn,
                 company_name=candidate.company_name, event_type=candidate.event_type,
                 description=candidate.description, verification_status="verified",
                 sources=[document.source], triggers=triggers,
                 confidence="evidence_and_registry", identification="matched",
                 attributes=candidate.attributes)


def run_once(*, collect=None, extract=None, save=None, rules=None):
    """Количество новых публикаций. При недоступном источнике повторит следующий проход."""
    if collect is None:
        from collectors.tenders import collect_documents
        collect = collect_documents
    if extract is None:
        from backend.ml_integration import extract_registered
        extract = extract_registered
    if save is None:
        from backend.database.events import save_result
        save = save_result
    if rules is None:
        rules = load_rules()

    published = 0
    try:
        documents = iter(collect())
    except OSError:
        logger.exception("Источник недоступен")
        return published
    while True:
        try:
            raw = next(documents)
        except StopIteration:
            return published
        except OSError:
            logger.exception("Источник прервал выдачу")
            return published
        try:
            document = RawDocument.model_validate(raw)
        except ValidationError as exc:
            logger.warning("Некорректный документ: %s", exc)
            continue
        try:
            candidate = Candidate.model_validate(extract(document))
            if not candidate.evidence_matches(document):
                candidate = Candidate(status="unverified", reason="Цитата отсутствует в документе")
        except ValidationError as exc:
            candidate = Candidate(status="unverified", reason=f"Ошибка формата кандидата: {exc}")
        event = build_event(document, candidate, rules)
        published += save(document, candidate, event)
