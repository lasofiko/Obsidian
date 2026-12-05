"""Единая точка получения трёх связанных наборов для конструктора."""

from copy import deepcopy
import os
import requests
from pydantic import BaseModel, TypeAdapter
from datetime import datetime
from backend.models.contracts import Candidate
from backend.models.event import Event, Source, SelectionEvent
from shared.contracts import Company

from frontend.mock_data import COMPANIES, EVENTS, TRIGGERS


def load_data():
    return deepcopy((COMPANIES, EVENTS, TRIGGERS))


class DataUnavailable(Exception):
    pass


class PipelineStatus(BaseModel):
    id: int
    finished_at: datetime | None
    processed: int
    published: int
    error: str | None
    waiting_for_registry: bool = False


class Diagnostic(BaseModel):
    document_id: str
    source: Source
    candidate: Candidate
    outcome: str


def load_pipeline_status():
    try:
        url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
        response = requests.get(url + "/api/pipeline/status", timeout=8)
        response.raise_for_status()
        row = response.json()
        return PipelineStatus.model_validate(row).model_dump() if row is not None else None
    except requests.Timeout as exc:
        raise DataUnavailable("Истекло время ожидания статуса обработки.") from exc
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить статус обработки.") from exc


def load_candidates():
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/candidates", timeout=8)
        response.raise_for_status()
        rows = response.json()
        return [row.model_dump(mode="json") for row in TypeAdapter(list[Diagnostic]).validate_python(rows)]
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить результаты проверки документов.") from exc


def load_demo_materials():
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/demo/materials", timeout=8)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Expected list")
        return rows
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить демонстрационные материалы.") from exc


def load_demo_observations(filters=None, *, options=False):
    try:
        url = os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/demo/observations"
        if options:
            url += "/filters"
        response = requests.get(url, params={k: v for k, v in (filters or {}).items() if v}, timeout=8)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict if options else list):
            raise ValueError("Invalid response")
        return payload
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить сведения из источников.") from exc


def load_company(inn):
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + f"/api/companies/{inn}", timeout=8)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return Company.model_validate(response.json()).model_dump(mode="json")
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить сведения из реестра. Повторите запрос.") from exc


def load_companies(search):
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/companies",
                                params={"search": search, "limit": 50}, timeout=8)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Expected list")
        return [Company.model_validate(item).model_dump(mode="json") for item in payload]
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось выполнить поиск по реестру.") from exc


def load_filter_options():
    try:
        response = requests.get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/selection/filters", timeout=8)
        response.raise_for_status()
        options = response.json()
        if not isinstance(options, dict) or any(not isinstance(v, list) or any(not isinstance(x, str) for x in v) for v in options.values()):
            raise ValueError("Invalid filters")
        return options
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить параметры выборки.") from exc


def load_events(mode, filters=None):
    if mode == "demo":
        companies, events, triggers = load_data()
        index = {c["company_id"]: c for c in companies}
        result = []
        for event in events:
            if event["event_type"] != "Победа в тендере":
                continue
            company = index[event["company_id"]]
            products = [{"type": "product", "product": t["recommendation"], "reason": t["reason"], "rule_id": t["trigger_id"]} for t in triggers if t["event_id"] == event["event_id"] and t["signal_type"] == "Продажи"]
            if products:
                result.append({"event_id": event["event_id"], "inn": company["inn"], "company_name": company["name"], "event_type": "construction_tender_won", "description": event["description"], "region": company["region"], "event_date": event["event_date"], "okved": company["okved"], "category": company["category"], "triggers": products, "sources": []})
        return result
    if mode != "api":
        raise DataUnavailable("Неизвестный режим получения данных.")
    try:
        url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
        if filters is None:
            response = requests.get(url + "/events", timeout=8)
        else:
            response = requests.get(url + "/api/selection", params={k: v for k, v in filters.items() if v}, timeout=8)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Expected list")
        model = Event if filters is None else SelectionEvent
        return [model.model_validate(item).model_dump(mode="json") for item in payload]
    except requests.Timeout as exc:
        raise DataUnavailable("Истекло время ожидания событий. Повторите запрос.") from exc
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить события. Проверьте доступность API и повторите поиск.") from exc
