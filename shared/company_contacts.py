"""Публичные каналы связи. Одна запись всегда указывает на страницу-источник."""
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, HttpUrl, model_validator

from shared.contracts import Inn

Channel = Literal["telegram", "max", "vk", "email"]
EMAIL = re.compile(r"[a-zA-Z0-9_+-]+(?:\.[a-zA-Z0-9_+-]+)*@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}")
_CHANNELS = {"t.me": "telegram", "telegram.me": "telegram", "max.ru": "max",
             "vk.com": "vk", "vk.ru": "vk", "vk.me": "vk"}
_PATHS = {
    "telegram": r"[a-zA-Z0-9_]{4,32}|(?:\+|joinchat/)[a-zA-Z0-9_-]{8,100}",
    "max": r"(?:u/|join/|c/|@)?[a-zA-Z0-9_-]{3,128}",
    "vk": r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{1,63}",
}


def social_link(href: str) -> tuple[str, str] | None:
    """Оставляем только прямые ссылки. Не переносим параметры и действия «Поделиться»."""
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    host = parts.netloc.lower().removeprefix("www.")
    channel = _CHANNELS.get(host)
    if not channel or parts.scheme not in {"http", "https", ""}:
        return None
    path = parts.path.removeprefix("/").removesuffix("/")
    if (not re.fullmatch(_PATHS[channel], path)
            or path.lower() in {"share", "share.php", "login", "join", "im", "feed", "away.php",
                                "iv", "proxy", "socks", "addstickers", "confirmphone", "login.php"}
            or re.fullmatch(r"(?:wall|photo|video|clip|topic|album)-?\d+_\d+", path)):
        return None
    return channel, f"https://{host}/{path}"


class CompanyContact(BaseModel):
    channel: Channel
    value: str
    source_url: HttpUrl

    @model_validator(mode="after")
    def check_link(self):
        if self.source_url.scheme != "https" or self.source_url.username or self.source_url.password:
            raise ValueError("Недопустимый адрес источника")
        if self.channel == "email":
            if len(self.value) > 254 or not EMAIL.fullmatch(self.value):
                raise ValueError("Некорректный адрес почты")
        elif social_link(self.value) != (self.channel, self.value):
            raise ValueError("Ссылка не соответствует каналу")
        return self


class CompanyContacts(BaseModel):
    inn: Inn
    checked_at: AwareDatetime
    status: Literal["ok", "empty", "unconfirmed", "partial"]
    contacts: list[CompanyContact]

    @model_validator(mode="after")
    def check_result(self):
        if bool(self.contacts) != (self.status in {"ok", "partial"}):
            raise ValueError("Статус поиска не соответствует списку контактов")
        return self
