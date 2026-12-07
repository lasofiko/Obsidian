"""Общий JSON-интерфейс модели и адаптер OpenAI-совместимого HTTP API."""

import json
import logging
import os
import re
import shlex
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from math import isfinite
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


logger = logging.getLogger(__name__)
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens",
                "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")


def _log_usage(model, response):
    supplied = response.get("usage")
    if not isinstance(supplied, dict):
        return
    usage = {key: value for key in USAGE_FIELDS
             if type(value := supplied.get(key)) is int and value >= 0}
    if usage:
        logger.info("%s", json.dumps({"event": "llm_usage",
                                       "model_fingerprint": sha256(model.encode()).hexdigest()[:16],
                                       "usage": usage}))


class ClassificationError(Exception):
    """Модель недоступна или не вернула ожидаемый результат."""


class DocumentTooLong(ClassificationError):
    """The document exceeds the configured single-request input budget."""


class GatewayUnavailable(ClassificationError):
    """The transport failed before the gateway returned a response."""


MAX_INPUT_CHARS = 64_000
MAX_RESPONSE_BYTES = 256 * 1024


class GatewayError(ClassificationError):
    def __init__(self, status: int, detail: str, *, retry_after: float | None = None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"API модели вернул HTTP {status}" + (f" — {detail}" if detail else ""))


def _retry_after(error: HTTPError) -> float | None:
    headers = error.headers or {}
    value = next((value.strip() for name, value in headers.items() if name.lower() == "retry-after"), "")
    if not value:
        return None
    if re.fullmatch(r"[0-9]+", value):
        seconds = float(value)
        return seconds if isfinite(seconds) else None
    try:
        target = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())


def _http_error_detail(error: HTTPError, api_key: str) -> str:
    try:
        raw = error.read(8192).decode("utf-8", errors="replace") if error.fp is not None else ""
    except OSError:
        raw = ""
    finally:
        error.close()

    detail = ""
    try:
        payload = json.loads(raw)
    except ValueError:
        title = re.search(r"<title\b[^>]*>([^<]{0,250})</title\s*>", raw, re.I)
        if title or "text/html" in (error.headers or {}).get("Content-Type", "").lower():
            detail = "шлюз вернул HTML вместо ответа API"
            if title:
                detail += f": {unescape(title[1])}"
    else:
        value = payload.get("error", payload) if isinstance(payload, dict) else None
        if isinstance(value, dict):
            fields = (value.get(field) for field in ("code", "message", "detail"))
            detail = ": ".join(field for field in fields if isinstance(field, str) and field)
        elif isinstance(value, str):
            detail = value

    headers = error.headers or {}
    request_id = headers.get("x-request-id") or headers.get("x-correlation-id") or headers.get("cf-ray") or ""
    if re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", request_id):
        detail = " · ".join(filter(None, (detail, f"request ID {request_id}")))
    if api_key:
        detail = detail.replace(api_key, "[ключ скрыт]")
    detail = re.sub(r"""(?i)\bBearer\s+[^\s,;"']+|\bsk-[a-zA-Z0-9._-]{8,}""", "[ключ скрыт]", detail)
    return " ".join("".join(c if c.isprintable() else " " for c in detail).split())[:400]


class JsonModel(Protocol):
    def complete_json(self, prompt: str, text: str) -> str:
        """Возвращает текст JSON-ответа модели."""


@dataclass(frozen=True)
class ChatCompletionsAdapter:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout: float = 30
    disable_thinking: bool = False
    ca_file: str | None = None

    def complete_json(self, prompt: str, text: str) -> str:
        if len(text) > MAX_INPUT_CHARS:
            raise DocumentTooLong("Документ превышает лимит одного запроса модели (64 000 символов)")
        url = self.base_url.rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ClassificationError("Адрес API модели должен быть HTTP(S) URL без учётных данных")
        if not parsed.path.endswith("/chat/completions"):
            url += "/chat/completions"
        context = None
        if self.ca_file:
            if parsed.scheme != "https":
                raise ClassificationError("LLM_CA_FILE можно использовать только с HTTPS")
            try:
                context = ssl.create_default_context(cafile=self.ca_file)
            except OSError:
                raise ClassificationError("Не удалось загрузить сертификаты из LLM_CA_FILE") from None
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 4096,
        }
        if self.disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        request = Request(
            url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"},
        )
        request.add_unredirected_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urlopen(request, timeout=self.timeout, context=context) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ClassificationError("Ответ модели превышает допустимый размер")
                response_payload = json.loads(body)
                if isinstance(response_payload, dict):
                    _log_usage(self.model, response_payload)
                content = response_payload["choices"][0]["message"]["content"]
        except HTTPError as exc:
            delay = _retry_after(exc)
            raise GatewayError(exc.code, _http_error_detail(exc, self.api_key), retry_after=delay) from None
        except OSError:
            raise GatewayUnavailable("API модели временно недоступен") from None
        except (KeyError, IndexError, TypeError, ValueError):
            raise ClassificationError("API модели вернул неожиданный формат ответа") from None
        if not isinstance(content, str) or not content.strip():
            raise ClassificationError("Модель вернула пустой или нестроковый ответ")
        return content


def _read_gateway_file(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ClassificationError("Не удалось прочитать локальный .env") from None
    settings = {}
    for line in lines:
        name, _, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if name not in {"LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_CA_FILE"}:
            continue
        try:
            tokens = shlex.split(value, comments=True)
        except ValueError:
            raise ClassificationError(f"Некорректное значение {name} в локальном .env") from None
        if not tokens:
            continue
        if len(tokens) != 1:
            raise ClassificationError(f"Некорректное значение {name} в локальном .env")
        settings[name] = tokens[0]
    return settings


def model_from_environment(*, env_file: Path | None = None) -> ChatCompletionsAdapter:
    settings = os.environ
    if env_file is not None and not (settings.get("LLM_BASE_URL") or settings.get("DEEPSEEK_API_KEY")):
        local = _read_gateway_file(env_file)
        if local.get("LLM_BASE_URL"):
            settings = local
    gateway = settings.get("LLM_BASE_URL")
    if gateway:
        key = settings.get("LLM_API_KEY")
        model = settings.get("LLM_MODEL")
        if not key or not model:
            raise ClassificationError("Для шлюза нужны LLM_API_KEY и LLM_MODEL")
        return ChatCompletionsAdapter(gateway, key, model, ca_file=settings.get("LLM_CA_FILE") or None)

    key = os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise ClassificationError("В окружении worker не задан DEEPSEEK_API_KEY или адрес шлюза LLM_BASE_URL")
    return ChatCompletionsAdapter(
        "https://api.deepseek.com", key, os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
        disable_thinking=True,
    )
