"""Adapt real archived news and normalized official exports to the existing inbox."""
import hashlib
import json
import logging
import os
import re
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.models.contracts import Candidate, RawDocument
from backend.repositories.ml_registry import PostgresRegistry
from backend.rules import load_catalog
from ml.entity_resolver import CompanyQuery, company_name_key, normalize_company, normalize_text, resolve_company
from ml.news_parser import NewsEvent, NewsResult, _validate_evidence
from ml.validator import date_is_named, INN, QUOTED_COMPANY
from shared.contracts import RawRecord

logger = logging.getLogger(__name__)


def _lines(path, model, *, complete_only=False):
    with Path(path).open("rb") as file:
        for line_number, line in enumerate(file, 1):
            if complete_only and not line.endswith(b"\n"):
                # The collector/parser may still be appending this record.
                break
            if not line.strip():
                continue
            try:
                row = model.model_validate_json(line)
            except ValidationError:
                logger.warning("%s:%s — строка не соответствует формату %s", path, line_number, model.__name__)
                continue
            yield line_number, row


def news_records(raw_path, result_path):
    # Read completed results before the raw archive: a concurrent parser may
    # publish a result for an article appended after the first raw-file read.
    results = list(_lines(result_path, NewsResult, complete_only=True))
    documents = {doc.document_id: doc for _, doc in _lines(raw_path, RawDocument, complete_only=True)}
    for line_number, result in results:
        doc = documents.get(result.document_id)
        if doc is None or doc.source != result.source:
            logger.warning("%s:%s — не найден исходный документ с тем же источником", result_path, line_number)
            continue
        if not doc.source.name.strip():
            logger.warning("%s:%s — в исходном документе отсутствует название источника", result_path, line_number)
            continue
        yield from records_for_news(doc, result)


def records_for_news(doc, result):
    for event in result.events:
        signature = event.model_dump_json(exclude={"description"})
        key = hashlib.sha256(signature.encode()).hexdigest()
        yield RawRecord(source=doc.source.name, source_url=doc.source.url,
                        source_record_id=f"news:{doc.document_id}:{key}", text=doc.text,
                        metadata={"document_type": "news_event", "news_event": event.model_dump(mode="json")})


def configured_news_paths():
    raw, result = os.getenv("NEWS_INPUT_FILE"), os.getenv("NEWS_RESULTS_FILE")
    if bool(raw) != bool(result):
        raise ValueError("NEWS_INPUT_FILE и NEWS_RESULTS_FILE задаются вместе")
    if not raw and os.getenv("NEWS_ARCHIVE_AUTO", "1") == "1":
        archive_dir = Path(os.getenv("SIGNAL_INPUT_DIR", "/app/signal-input"))
        raw_file, result_file = archive_dir / "news.jsonl", archive_dir / "news-events.jsonl"
        if raw_file.is_file() and result_file.is_file():
            raw, result = raw_file, result_file
    if raw and result:
        if Path(raw).resolve() == Path(result).resolve():
            raise ValueError("Архив исходных статей и результатов должен различаться")
        return Path(raw), Path(result)
    return None


def configured_inputs(*, include_official=True):
    if paths := configured_news_paths():
        yield lambda: news_records(*paths)
    if include_official and (path := os.getenv("OFFICIAL_SIGNALS_FILE")):
        yield lambda: official_records(path)


def official_records(path):
    for line_number, record in _lines(path, RawRecord):
        if record.metadata.get("document_type") != "structured_signal":
            logger.warning("%s:%s — ожидается запись structured_signal", path, line_number)
            continue
        yield record


class ReportPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    year: int = Field(ge=1900, le=2100)
    unit: Literal["RUB", "THOUSAND_RUB"]
    values: dict[Literal["revenue", "profit", "receivables", "inventory", "raw_material_cost"], int | float]


class OfficialSignal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["financial_statement", "company_registration", "bankruptcy_filing", "supplier_registry", "procurement_activity"]
    company_name: str
    inn: str
    event_date: date
    evidence: str = Field(min_length=1)
    current: ReportPeriod | None = None
    previous: ReportPeriod | None = None


HOSTS = {
    "financial_statement": {"bo.nalog.gov.ru"},
    "company_registration": {"egrul.nalog.ru"},
    "bankruptcy_filing": {"bankrot.fedresurs.ru", "fedresurs.ru", "kad.arbitr.ru"},
    "supplier_registry": {"zakupki.gov.ru"},
    "procurement_activity": {"zakupki.gov.ru"},
}
BANKRUPTCY_APPLICATION = r"заявлени[ея]\s+о\s+банкротстве(?:\s+(?:компании|должника))?"
BANKRUPTCY_FILED = re.compile(
    rf"\b(?:подан[оаы]?|подал[аи]?)\s+(?:в\s+суд\s+)?{BANKRUPTCY_APPLICATION}\b"
    rf"|\b{BANKRUPTCY_APPLICATION}\s+(?:уже\s+)?подан[оаы]?\b"
)
BANKRUPTCY_FILING_UNCERTAIN = re.compile(
    rf"\b(?:не\s+(?:(?:был[оаи]?|будет|успел\w*|смог\w*)\s+)?пода\w*|если|в\s+случае"
    rf"|отозва\w*|отзыв\w*\s+{BANKRUPTCY_APPLICATION}|возвращен\w*|отказано\s+в\s+принятии)\b"
)
METRIC_LABELS = {"revenue": "Выручка", "profit": "Чистая прибыль",
                 "receivables": "Дебиторская задолженность", "inventory": "Запасы",
                 "raw_material_cost": "Затраты на сырьё"}
METRIC_FEATURES = {"revenue": "revenue_growth", "profit": "profit_growth",
                   "receivables": "receivables_growth", "inventory": "inventory_growth",
                   "raw_material_cost": "cost_growth"}


def financial_features(signal, thresholds):
    current, previous = signal.current, signal.previous
    if not current or not previous or current.unit != previous.unit or current.year != previous.year + 1 or signal.event_date != date(current.year, 12, 31):
        raise ValueError("Нужны два соседних годовых периода и дата окончания отчётного года")
    features = {"financial_periods": [previous.model_dump(), current.model_dump()], "changes_pct": {}}
    for metric, label in METRIC_LABELS.items():
        old, new = previous.values.get(metric), current.values.get(metric)
        if old is None or new is None:
            continue
        # The normalized extract must contain the original labelled values and years.
        for period, amount in ((previous.year, old), (current.year, new)):
            if not re.search(rf"(?<!\w){re.escape(f'{label} {period}: {amount}')}(?![\d.,])", signal.evidence):
                raise ValueError("Данные отчётности отсутствуют в подтверждающей выдержке")
        if old <= 0 or new < 0:
            continue
        change = round((new - old) / old * 100, 4)
        features["changes_pct"][metric] = change
        feature = METRIC_FEATURES[metric]
        features[feature] = change >= thresholds[feature]
        if metric == "revenue":
            features["revenue_decline"] = change <= -thresholds["revenue_decline"]
    # Profit alone is insufficient to offer a deposit; liquidity is not measured here.
    features["profit_growth_observed"] = features.pop("profit_growth", False)
    return features


def _candidate(inn, name, event_type, day, evidence, attributes, registry):
    company, reason = resolve_company(CompanyQuery(name, inn), registry=registry, raise_on_dependency_error=True)
    if company is None:
        return Candidate(status="unverified", inn=inn, company_name=name, event_type=event_type, reason=reason)
    identity = f"{company.inn}:{event_type}:{day}:{normalize_text(evidence)}"
    key = hashlib.sha256(identity.encode()).hexdigest()
    return Candidate(status="verified", reason="Дословная цитата и сверка ИНН с реестром МСП",
                     event_key=f"signal:{key}", inn=company.inn, company_name=company.name,
                     event_type=event_type, event_date=day, description=evidence, evidence=evidence,
                     attributes=attributes)


def _extract_news_signal(record, registry, catalog, today):
    try:
        event = NewsEvent.model_validate_json(json.dumps(record.metadata["news_event"]))
    except (ValidationError, KeyError):
        return Candidate(status="unverified", reason="Некорректный формат извлечённого события новости")
    try:
        doc = RawDocument(document_id=record.source_record_id, text=record.text,
                          source={"name": record.source, "url": record.source_url})
        _validate_evidence(doc, event)
        if event.event_type in {"tender_won", "court_enforcement", "industry_support"}:
            raise ValueError("Для закупки, суда и отраслевой программы требуется специализированный первоисточник")
        if event.scope != "company":
            raise ValueError("Новость относится к отрасли и не подтверждает событие компании")
        if event.company_role == "customer":
            raise ValueError("Новость указывает роль заказчика. Нужна компания, с которой происходит событие")
        termination = (event.event_type == "large_contract_signed" and event.stage == "cancelled"
                       and bool(re.search(r"расторг\w*", normalize_text(event.evidence))))
        if event.stage not in {"completed", "in_progress"} and not termination:
            raise ValueError("Стадия события не подтверждает состоявшееся или выполняемое действие")
        if not event.inn:
            raise ValueError("В цитате нет подтверждённого ИНН компании")
        if not event.event_date:
            raise ValueError("В цитате нет полной даты события")
        named = {company_name_key(" ".join(match.groups()))
                 for match in QUOTED_COMPANY.finditer(normalize_company(event.evidence))}
        if named - {company_name_key(event.company_name)}:
            raise ValueError("В цитате несколько компаний. Требуется однозначное определение участника")
        if not 0 <= (today - event.event_date).days <= catalog.max_news_age_days:
            raise ValueError("Дата события вне периода актуальности")
    except ValueError as exc:
        return Candidate(status="unverified", reason=str(exc), event_type=event.event_type)

    return _candidate(event.inn, event.company_name, event.event_type, event.event_date, event.evidence,
                      {"channel": "news", "stage": event.stage, "company_role": event.company_role}, registry)


def extract_signal(record, registry=None, catalog=None, today=None):
    registry = registry or PostgresRegistry()
    catalog = catalog or load_catalog()
    today = today or date.today()
    if record.metadata.get("document_type") == "news_event":
        return _extract_news_signal(record, registry, catalog, today)

    try:
        signal = OfficialSignal.model_validate(record.metadata["signal"])
        if record.source_url.scheme != "https" or record.source_url.host not in HOSTS[signal.kind]:
            raise ValueError("Источник не соответствует типу официального события")
        name = company_name_key(signal.company_name)
        normalized = company_name_key(signal.evidence)
        if (signal.evidence not in record.text or not date_is_named(signal.event_date, signal.evidence)
                or set(INN.findall(signal.evidence)) != {signal.inn}
                or not name or not re.search(rf"(?<!\w){re.escape(name)}\s*[,(:–—-]*\s*инн\s*[:№]?\s*{re.escape(signal.inn)}(?!\d)", normalized)):
            raise ValueError("Недостаточно исходных доказательств компании, ИНН и даты")
        # A bankruptcy applicant may be a creditor, not the debtor. Require
        # the official subject label rather than inferring the role from proximity.
        subject = {"bankruptcy_filing": "должник", "supplier_registry": "поставщик",
                   "procurement_activity": "участник"}.get(signal.kind)
        if subject and not re.search(rf"\b{subject}\s*:\s*{re.escape(name)}(?!\w)", normalized):
            raise ValueError("Официальная запись не подтверждает роль компании")
        if not 0 <= (today - signal.event_date).days <= catalog.max_evidence_age_days:
            raise ValueError("Официальные сведения вне периода актуальности")
        if signal.kind == "bankruptcy_filing" and (
            not BANKRUPTCY_FILED.search(normalized) or BANKRUPTCY_FILING_UNCERTAIN.search(normalized)
        ):
            return Candidate(status="unverified", event_type=signal.kind, inn=signal.inn, company_name=signal.company_name,
                             reason="Цитата не подтверждает подачу действующего заявления о банкротстве")
        attrs = {"channel": "official_export"}
        if signal.kind == "financial_statement":
            attrs.update(financial_features(signal, catalog.financial_thresholds))
        else:
            attrs[{"company_registration": "registration", "bankruptcy_filing": "bankruptcy_filing",
                   "supplier_registry": "supplier_registry", "procurement_activity": "secured_application"}[signal.kind]] = True
        return _candidate(signal.inn, signal.company_name, signal.kind, signal.event_date, signal.evidence, attrs, registry)
    except (ValueError, KeyError):
        return Candidate(status="unverified", reason="Недостаточные, некорректные или неподтверждённые сведения исходного события")
