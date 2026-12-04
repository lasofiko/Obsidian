"""Общий JSON-интерфейс модели и адаптер OpenAI-совместимого HTTP API."""

import json
import os
from dataclasses import dataclass, field
from typing import Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class ClassificationError(Exception):
    """Модель недоступна или не вернула ожидаемый результат."""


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

    def complete_json(self, prompt: str, text: str) -> str:
        url = self.base_url.rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ClassificationError("Адрес API модели должен быть HTTP(S) URL без учётных данных")
        if not parsed.path.endswith("/chat/completions"):
            url += "/chat/completions"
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
            with urlopen(request, timeout=self.timeout) as response:
                content = json.load(response)["choices"][0]["message"]["content"]
        except HTTPError as exc:
            raise ClassificationError(f"API модели вернул HTTP {exc.code}") from None
        except OSError:
            raise ClassificationError("API модели временно недоступен") from None
        except (KeyError, IndexError, TypeError, ValueError):
            raise ClassificationError("API модели вернул неожиданный формат ответа") from None
        if not isinstance(content, str) or not content.strip():
            raise ClassificationError("Модель вернула пустой или нестроковый ответ")
        return content


def model_from_environment() -> ChatCompletionsAdapter:
    gateway = os.getenv("LLM_BASE_URL")
    if gateway:
        key = os.getenv("LLM_API_KEY")
        model = os.getenv("LLM_MODEL")
        if not key or not model:
            raise ClassificationError("Для шлюза нужны LLM_API_KEY и LLM_MODEL")
        return ChatCompletionsAdapter(gateway, key, model)

    key = os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise ClassificationError("В окружении worker не задан DEEPSEEK_API_KEY или адрес шлюза LLM_BASE_URL")
    return ChatCompletionsAdapter(
        "https://api.deepseek.com", key, os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
        disable_thinking=True,
    )
