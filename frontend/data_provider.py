"""Единая точка получения трёх связанных наборов для конструктора."""

from copy import deepcopy
from datetime import date, datetime
import os
from typing import Literal
from urllib.parse import quote

import requests
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, JsonValue, TypeAdapter

from backend.models.event import Event, SelectionEvent
from backend.runtime import SERVICE_KEY_HEADER
from shared.card_assistant import Explanation
from shared.company_contacts import CompanyContacts
from shared.contracts import Company, Inn, Text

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


class SourceFreshness(BaseModel):
    name: Text
    state: Literal["starting", "current", "degraded"]
    last_success_at: AwareDatetime | None


class DataStatus(BaseModel):
    state: Literal["starting", "updating", "current", "degraded"]
    collected_documents: int = Field(ge=0)
    processed_documents: int = Field(ge=0)
    verified_events: int = Field(ge=0)
    pending_documents: int = Field(ge=0)
    last_run_finished_at: AwareDatetime | None
    last_successful_run_at: AwareDatetime | None
    sources: list[SourceFreshness] = Field(default_factory=list)


DATA_STATUS = TypeAdapter(DataStatus)


class ProgramEvidence(BaseModel):
    kind: str | None = None
    quote: Text
    source_url: HttpUrl


class SectorAmendment(BaseModel):
    source_url: HttpUrl
    title: Text
    status: Literal["no_change", "requires_review"]
    reason: Text


class SectorProgram(BaseModel):
    program_id: Text
    title: Text
    source_url: HttpUrl
    source_name: Text
    opens_at: AwareDatetime
    closes_at: AwareDatetime
    stage: Literal["scheduled", "open", "closed"]
    evidence: list[ProgramEvidence]
    matched_count: int = Field(ge=0)
    reason: str | None = None
    product: str | None = None
    amendments: list[SectorAmendment] = Field(default_factory=list)


class SectorCompany(BaseModel):
    inn: Inn
    company_name: Text
    main_okved: Text
    region: Text
    registry_as_of: date
    reason: Text
    checks: list[str]
    risk_review: list[str] = Field(default_factory=list)
    credit_blocked: bool = False


class Notification(BaseModel):
    id: int = Field(gt=0)
    event_id: Text
    kind: Text
    payload: dict[str, JsonValue]


SECTOR_PROGRAMS = TypeAdapter(list[SectorProgram])
SECTOR_COMPANIES = TypeAdapter(list[SectorCompany])
NOTIFICATIONS = TypeAdapter(list[Notification])


def _api_headers(token=None):
    headers = {}
    if key := os.getenv("FACTSCOPE_API_KEY"):
        headers[SERVICE_KEY_HEADER] = key
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _api_get(url, *, token=None, **kwargs):
    if headers := _api_headers(token):
        response = requests.get(url, headers=headers, allow_redirects=False, **kwargs)
        if response.status_code in (301, 302, 303, 307, 308):
            raise requests.RequestException("Unexpected API redirect")
        return response
    return requests.get(url, **kwargs)


def _load_collection(path, adapter, error, *, params=None, timeout=8):
    url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
    try:
        response = _api_get(url + path, params=params, timeout=timeout)
        response.raise_for_status()
        return adapter.validate_python(response.json())
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable(error) from exc


def load_sector_programs():
    return _load_collection("/api/sector-programs", SECTOR_PROGRAMS,
                            "Не удалось получить программы отраслевого радара. Повторите запрос.")


def load_sector_companies(program_id, *, limit=50, offset=0, inn=None):
    params = {"inn": inn} if inn else {"limit": limit, "offset": offset}
    return _load_collection(f"/api/sector-programs/{quote(program_id, safe='')}/companies", SECTOR_COMPANIES,
                            "Не удалось получить компании по этой программе. Повторите запрос.",
                            params=params)


def load_notifications(after):
    return _load_collection("/notifications", NOTIFICATIONS,
                            "Автообновление недоступно. Записи можно обновить вручную.",
                            params={"after": after}, timeout=4)


def load_data_status() -> DataStatus:
    return _load_collection("/api/data-status", DATA_STATUS,
                            "Статус обновления недоступен. Повторите запрос.", timeout=4)


def load_pipeline_status():
    try:
        url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
        response = _api_get(url + "/api/pipeline/status", timeout=8)
        response.raise_for_status()
        row = response.json()
        if row is None or isinstance(row, dict) and set(row) == {"queue", "sources"}:
            return None
        return PipelineStatus.model_validate(row).model_dump()
    except requests.Timeout as exc:
        raise DataUnavailable("Истекло время ожидания статуса обработки.") from exc
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить статус обработки.") from exc


def load_demo_materials():
    try:
        response = _api_get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/demo/materials", timeout=8)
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
        response = _api_get(url, params={k: v for k, v in (filters or {}).items() if v}, timeout=8)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict if options else list):
            raise ValueError("Invalid response")
        return payload
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось получить сведения из источников.") from exc


def load_news_observations():
    url = os.getenv("FACTSCOPE_NEWS_EVENTS_URL")
    if not url:
        return []
    # This optional feed uses the news worker's schema. Keep its platform-specific
    # dependencies out of the workspace startup path.
    try:
        from ml.news_parser import NewsResult
    except ModuleNotFoundError as exc:
        if exc.name != "fcntl":
            raise
        raise DataUnavailable("Поток обработанных новостей доступен в Linux-окружении.") from exc
    try:
        response = requests.get(url, timeout=8)
        response.raise_for_status()
        # A concurrent append can leave the final JSONL record incomplete.
        lines = response.content.rpartition(b"\n")[0].splitlines()
        observations = {}
        for line in reversed(lines):
            if not line.strip():
                continue
            result = NewsResult.model_validate_json(line)
            source = result.source.model_dump(mode="json")
            for index, event in enumerate(result.events):
                row_id = f"{result.document_id}:{index}"
                observations.setdefault(row_id, {
                    **event.model_dump(mode="json"),
                    "id": row_id,
                    "kind": "live_news",
                    "source": source,
                })
        return list(observations.values())
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить обработанные новости.") from exc


def load_company(inn):
    try:
        response = _api_get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + f"/api/companies/{quote(inn, safe='')}", timeout=8)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return Company.model_validate(response.json()).model_dump(mode="json")
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить сведения из реестра. Повторите запрос.") from exc


def load_company_contacts(inn: str, website: str | None = None, *, token=None) -> CompanyContacts:
    base = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
    try:
        response = _api_get(f"{base}/api/companies/{quote(inn, safe='')}/contacts",
                                params={"website": website} if website else None, timeout=22, token=token)
        if response.status_code == 401:
            raise DataUnavailable("Войдите как менеджер, чтобы искать контакты компании.")
        if response.status_code == 404:
            raise DataUnavailable("Компания с этим ИНН не найдена в реестре МСП.")
        if response.status_code == 422:
            raise DataUnavailable("Проверьте адрес сайта. Укажите публичную HTTPS-страницу без параметров после знака «?».")
        if response.status_code == 503:
            raise DataUnavailable("Источник контактов недоступен. Повторите поиск позже.")
        response.raise_for_status()
        result = CompanyContacts.model_validate(response.json())
        if result.inn != inn:
            raise DataUnavailable("ИНН в ответе не совпадает с ИНН компании. Повторите поиск.")
        return result
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить контакты компании. Повторите поиск.") from exc


def load_companies(search):
    try:
        response = _api_get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/companies",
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
        response = _api_get(os.getenv("API_URL", "http://localhost:8000").rstrip("/") + "/api/selection/filters", timeout=8)
        response.raise_for_status()
        options = response.json()
        if not isinstance(options, dict) or any(not isinstance(v, list) or any(not isinstance(x, str) for x in v) for v in options.values()):
            raise ValueError("Invalid filters")
        return options
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось загрузить параметры выборки.") from exc


def load_event(event_id):
    base = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
    try:
        response = _api_get(f"{base}/api/events/{quote(event_id, safe='')}", timeout=8)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return SelectionEvent.model_validate(response.json()).model_dump(mode="json")
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Не удалось открыть карточку из уведомления.") from exc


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
            response = _api_get(url + "/events", timeout=8)
        else:
            response = _api_get(url + "/api/selection", params={k: v for k, v in filters.items() if v}, timeout=8)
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


class ManagerAccessRequired(DataUnavailable):
    pass


class RecommendationPageChanged(DataUnavailable):
    pass


class AdminAccessRequired(DataUnavailable):
    pass


def admin_api(path, token, *, params=None, payload=None):
    url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
    try:
        response = requests.request("POST" if payload is not None else "GET",
                                    url + "/api/admin/" + path, params=params, json=payload,
                                    headers=_api_headers(token),
                                    timeout=10, allow_redirects=False)
        if response.status_code in (401, 403):
            raise AdminAccessRequired("Введите действующий ключ администратора.")
        if response.status_code == 409:
            raise DataUnavailable(response.json()["detail"])
        if response.status_code == 422:
            raise DataUnavailable("Проверьте поля решения и повторите сохранение.")
        if not response.ok or response.is_redirect:
            raise DataUnavailable("Кабинет администратора временно недоступен. Повторите запрос.")
        return response.json()
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise DataUnavailable("Кабинет администратора временно недоступен. Повторите запрос.") from exc


def recommendation_api(path, *, method="GET", params=None, payload=None, token=None):
    """Call FactScope, keeping manager credentials out of URLs and caches."""
    url = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
    try:
        response = requests.request(method, url + path, params=params, json=payload, headers=_api_headers(token),
                                    timeout=10, allow_redirects=False)
        if response.status_code == 401:
            raise ManagerAccessRequired("Ключ менеджера недействителен или доступ отозван.")
        if response.status_code == 404:
            raise DataUnavailable("Запись больше недоступна. Обновите подборку.")
        if response.status_code == 409:
            raise RecommendationPageChanged("Подборка обновилась. Показана первая страница.")
        if response.status_code == 422:
            raise DataUnavailable("Проверьте параметры запроса и обновите подборку.")
        if not response.ok or response.is_redirect:
            raise DataUnavailable("Сервис рекомендаций недоступен. Повторите запрос позже.")
        return None if response.status_code == 204 else response.json()
    except (requests.RequestException, ValueError) as exc:
        raise DataUnavailable("Сервис рекомендаций недоступен. Повторите запрос позже.") from exc


def load_card_explanation(target, question, *, token=None):
    try:
        payload = recommendation_api("/api/assistant/explain", method="POST",
                                     payload={**target, "question": question}, token=token)
        return Explanation.model_validate(payload)
    except (DataUnavailable, ValueError) as exc:
        raise DataUnavailable("Помощник временно недоступен. Карточка и её источники остаются доступны.") from exc
