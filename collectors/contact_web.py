"""Загрузка публичных страниц компаний без повторного DNS-запроса при соединении."""

import re
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
from time import monotonic
from urllib.parse import urljoin, urlsplit

import idna
import urllib3

_MAX_BYTES = 2_000_000
_AZURE_PLATFORM = ip_address("168.63.129.16")  # Classified as global, routed to the host on Azure.
_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="contact-dns")
AGENT = "FactScope/1.0"


def normalize_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\x00-\x1f\x7f\\]", url):
        raise ValueError("Некорректный адрес сайта")
    url = url.strip()
    parts = urlsplit(url if "://" in url else "https://" + url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.port not in (None, 443) or parts.netloc.endswith(":")):
        raise ValueError("Укажите публичный HTTPS-сайт без данных для входа")
    host = idna.encode(parts.hostname.removesuffix("."), uts46=True, std3_rules=True).decode("ascii")
    if ("." not in host or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
            or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", host.rsplit(".", 1)[1])):
        raise ValueError("Нужен домен публичного сайта")
    return parts._replace(netloc=host, path=parts.path or "/", fragment="").geturl()


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError("Время загрузки сайта истекло")
    return left


def _address(host, deadline):
    # getaddrinfo ignores socket timeouts. Limit concurrent lookups and the caller's wait.
    lookup = _DNS.submit(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    try:
        records = lookup.result(timeout=_remaining(deadline))
    finally:
        lookup.cancel()
    if not records:
        raise OSError("Не найден адрес сайта")
    ips = [ip_address(record[4][0]) for record in records]
    for ip in ips:
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip == _AZURE_PLATFORM
                or (ip.version == 6 and (ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo))):
            raise ValueError("Сайт указывает на непубличный адрес")
    return str(min(ips, key=lambda ip: ip.version))


def _read(response, deadline, robots):
    content_type = response.headers.get("Content-Type", "").lower()
    allowed = {"text/plain"} if robots else {"text/html", "application/xhtml+xml"}
    if content_type.partition(";")[0].strip() not in allowed:
        raise OSError("Неожиданный тип содержимого сайта")
    body = bytearray()
    while chunk := response.read1(65536):
        _remaining(deadline)
        body.extend(chunk)
        if len(body) > _MAX_BYTES:
            raise OSError("Превышен размер страницы")
    if re.search(r"charset=[\"' ]*(?:windows-1251|cp1251)", content_type):
        return body.decode("cp1251", errors="replace")
    try:
        return body.decode("utf-8-sig")
    except UnicodeError:
        return body.decode("cp1251", errors="replace")


def _fetch(url, timeout, *, robots, check_redirect=None):
    deadline = monotonic() + timeout
    domain = urlsplit(url).hostname.removeprefix("www.")
    for hop in range(4):
        parts = urlsplit(url)
        host = parts.hostname
        if host.removeprefix("www.") != domain:
            raise ValueError("Перенаправление на другой сайт")
        if hop and check_redirect is not None:
            check_redirect(url)
        address = _address(host, deadline)
        # Pin the socket to the validated IP while preserving SNI, certificate checks and Host.
        with urllib3.HTTPSConnectionPool(address, server_hostname=host, assert_hostname=host,
                                         cert_reqs="CERT_REQUIRED") as pool:
            target = parts.path + ("?" + parts.query if parts.query else "")
            try:
                with pool.urlopen("GET", target, headers={"Host": host, "User-Agent": AGENT},
                                  timeout=urllib3.Timeout(total=_remaining(deadline)), retries=False,
                                  redirect=False, preload_content=False) as response:
                    if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                        url = normalize_url(urljoin(url, response.headers["Location"]))
                        continue
                    if robots and response.status in (404, 410):
                        return url, ""
                    if response.status != 200:
                        raise OSError(f"Сайт вернул HTTP {response.status}")
                    return url, _read(response, deadline, robots)
            except urllib3.exceptions.HTTPError as exc:
                raise OSError("Ошибка соединения с сайтом") from exc
    raise OSError("Превышен лимит перенаправлений")


def fetch_page(url: str, *, timeout: float = 5,
               check_redirect: Callable[[str], None] | None = None) -> tuple[str, str]:
    return _fetch(normalize_url(url), timeout, robots=False, check_redirect=check_redirect)


def fetch_robots(origin: str, *, timeout: float = 5) -> str:
    return _fetch(urljoin(normalize_url(origin), "/robots.txt"), timeout, robots=True)[1]
