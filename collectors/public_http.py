"""Публичные запросы с проверкой robots.txt и ограничением частоты."""

import re
import time
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests

from collectors.news_sources import AGENT, domain, same_source


class AccessDenied(OSError):
    """Источник ограничил запросы на текущем проходе."""


class PublicFetcher:
    def __init__(self, base: str, delay: float = 1.5, timeout: float = 15):
        self.base = base
        self.delay = delay
        self.timeout = timeout
        self.last = {}
        self.robots = {}
        self.blocked = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": AGENT, "Accept-Language": "ru,en;q=0.5"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.session.close()

    def _request(self, url):
        host = domain(url)
        wait = self.delay - (time.monotonic() - self.last.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        try:
            with self.session.get(url, timeout=self.timeout, allow_redirects=False, stream=True) as response:
                status = response.status_code
                if status in {401, 403, 429}:
                    self.blocked = f"{url}: HTTP {status}, источник приостановлен"
                    raise AccessDenied(self.blocked)
                if status != 200:
                    return status, response.headers.get("Location"), ""
                body = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > 3_000_000:
                        raise OSError(f"{url}: превышен предел размера ответа")
                encoding = response.encoding
                if not encoding or encoding.lower() == "iso-8859-1":
                    try:
                        return status, None, body.decode("utf-8-sig")
                    except UnicodeError:
                        encoding = "windows-1251"
                return status, None, body.decode(encoding, errors="replace")
        except requests.RequestException as exc:
            raise OSError(f"{url}: {exc}") from exc
        finally:
            self.last[host] = time.monotonic()

    def _validate_url(self, url):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.username or parts.password or parts.port is not None
                or not same_source(url, self.base)):
            raise OSError(f"{url}: адрес вне публичного источника")

    def _check_robots(self, url):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            robots = origin + "/robots.txt"
            for _ in range(5):
                self._validate_url(robots)
                status, location, body = self._request(robots)
                if status not in {301, 302, 303, 307, 308} or not location:
                    break
                robots = urljoin(robots, location)
            policy = RobotFileParser(robots)
            if status in {404, 410}:
                lines = []
            elif status == 200 and not re.search(r"<(?:html|!doctype)\b", body[:500], re.I):
                lines = body.lstrip("\ufeff").splitlines()
            else:
                raise OSError(f"{robots}: robots.txt недоступен (HTTP {status})")
            policy.parse(lines)
            # urllib reduces the robots rule '/?' to '/', although it only matches query URLs.
            clean_lines = [line for line in lines if not re.fullmatch(
                r"\s*(?:disallow|allow)\s*:\s*/\?\s*(?:#.*)?", line, re.I,
            )]
            clean_policy = policy
            if clean_lines != lines:
                clean_policy = RobotFileParser(robots)
                clean_policy.parse(clean_lines)
            self.robots[origin] = (policy, clean_policy)
        policy, clean_policy = self.robots[origin]
        if "?" not in url.split("#", 1)[0]:
            policy = clean_policy
        if not policy.can_fetch(AGENT, url):
            raise OSError(f"{url}: запрещено robots.txt")
        delay = policy.crawl_delay(AGENT) or policy.crawl_delay("*") or 0
        self.delay = max(self.delay, delay)

    def get(self, url):
        for _ in range(5):
            if self.blocked:
                raise AccessDenied(self.blocked)
            self._validate_url(url)
            self._check_robots(url)
            status, location, text = self._request(url)
            if status == 200:
                if re.search(r"<title[^>]*>[^<]*(?:anubis|just a moment|access denied|проверка браузера)", text[:16000], re.I):
                    self.blocked = f"{url}: получена страница ограничения доступа"
                    raise AccessDenied(self.blocked)
                return text
            if status not in {301, 302, 303, 307, 308} or not location:
                raise OSError(f"{url}: HTTP {status}")
            url = urljoin(url, location)
        raise OSError(f"{url}: слишком много перенаправлений")
