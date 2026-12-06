"""Итоговые PDF Магаданэлектросети и публичные карточки ZakazRF."""

import argparse
import hashlib
import logging
import re
import ssl
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from bs4.element import Tag
from requests.adapters import HTTPAdapter

from collectors.news_sources import AGENT
from collectors.public_http import AccessDenied, PublicFetcher
from shared.contracts import RawRecord

MAGADAN = "https://oaomes.ru"
MAGADAN_CURRENT = MAGADAN + "/v2/b2b/zak/"
MAGADAN_ARCHIVE = MAGADAN + "/v2/b2b/arh/"
ZAKAZRF = "https://223etp.zakazrf.ru"
ZAKAZRF_INDEX = ZAKAZRF + "/NotificationEX/"
ZAKAZRF_CARD = re.compile(r"/NotificationEX/id/[1-9][0-9]*/?")
ZAKAZRF_INTERMEDIATE = Path(__file__).with_name("certificates") / "globalsign-gcc-r6-alphassl-ca-2025.crt"
ZAKAZRF_FIELDS = {
    "Номер извещения": "purchase_number",
    "Наименование закупки": "subject",
    "Статус закупки": "notice_status",
    "Способ закупки": "method",
    "Начальная цена": "initial_price",
    "Валюта": "currency",
}
MAGADAN_FILE = re.compile(r"/iblock/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+[.]pdf", re.I)
FINAL_LABEL = re.compile(r"\bпротокол\s+(?:подведения\s+итогов|итог(?:овый|ов|и)?)(?:\b|_)", re.I)
CANCELLATION_LABEL = re.compile(r"\bпротокол\s+об\s+отмене\b", re.I)
MAX_PDF_BYTES = 16 * 1024 * 1024
logger = logging.getLogger(__name__)


def _text(node: Tag) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _public_url(base: str, href: str) -> str:
    try:
        parts = urlsplit(urljoin(base, href))
        if (parts.scheme == "https" and parts.hostname and not parts.username
                and not parts.password and parts.port is None):
            return parts._replace(fragment="").geturl()
    except ValueError:
        pass
    return ""


def _magadan_file(base: str, href: str) -> str:
    url = _public_url(base, href)
    parts = urlsplit(url)
    if parts.query:
        return ""
    if parts.hostname == "s3.regru.cloud" and parts.path.startswith("/oaomes/"):
        path = parts.path[len("/oaomes"):]
    elif parts.hostname in ("oaomes.ru", "www.oaomes.ru", "oaomes.s3.regru.cloud"):
        path = parts.path
    else:
        return ""
    return url if MAGADAN_FILE.fullmatch(path) else ""


def magadan_links(html: str, page_url: str) -> list[str]:
    page = BeautifulSoup(html, "html.parser")
    links = (
        _magadan_file(page_url, anchor["href"])
        for anchor in page.select(".trade-files .subfiles a[href]")
        if FINAL_LABEL.search(_text(anchor))
    )
    return list(dict.fromkeys(filter(None, links)))


def _download_magadan_pdf(session: requests.Session, url: str) -> bytes:
    if not _magadan_file(MAGADAN, url):
        raise OSError("Ссылка выходит за пределы хранилища заказчика")
    try:
        with session.get(url, headers={"User-Agent": AGENT}, timeout=20,
                         stream=True, allow_redirects=False) as response:
            if response.status_code in {401, 403, 429}:
                raise AccessDenied(f"{url}: HTTP {response.status_code}")
            if response.status_code != 200:
                raise OSError(f"{url}: HTTP {response.status_code}")
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                payload.extend(chunk)
                if len(payload) > MAX_PDF_BYTES:
                    raise OSError(f"{url}: превышен предел размера PDF")
    except requests.RequestException as exc:
        raise OSError(f"{url}: {exc}") from exc
    if not payload.startswith(b"%PDF-"):
        raise OSError(f"{url}: сервер не вернул PDF")
    return bytes(payload)


def collect_magadan(
    *, limit: int = 10, pages: int = 2,
    fetch: Callable[[str], str] | None = None,
    fetch_pdf: Callable[[str], bytes] | None = None,
) -> Iterator[RawRecord]:
    from collectors.tenders import TenderPdfWithoutText, _pdf_text

    if fetch is None and fetch_pdf is None:
        with ExitStack() as stack:
            listings = stack.enter_context(PublicFetcher(MAGADAN))
            download_clients = {}

            def read_pdf(url):
                host = urlsplit(url).netloc
                if host not in download_clients:
                    download_clients[host] = stack.enter_context(PublicFetcher(f"https://{host}"))
                client = download_clients[host]
                client._check_robots(url)
                host_key = host.removeprefix("www.")
                wait = client.delay - (time.monotonic() - client.last.get(host_key, 0))
                if wait > 0:
                    time.sleep(wait)
                try:
                    return _download_magadan_pdf(client.session, url)
                finally:
                    client.last[host_key] = time.monotonic()

            yield from collect_magadan(limit=limit, pages=pages, fetch=listings.get, fetch_pdf=read_pdf)
        return
    if fetch is None or fetch_pdf is None:
        raise ValueError("Для тестового прогона укажите обе функции чтения")

    archive_pages = [MAGADAN_ARCHIVE]
    archive_pages += [f"{MAGADAN_ARCHIVE}?PAGEN_1={page}" for page in range(2, pages + 1)]
    seen_urls = set()
    seen_payloads = set()
    errors = []
    for page_url in [MAGADAN_CURRENT, *archive_pages]:
        try:
            urls = magadan_links(fetch(page_url), page_url)
        except AccessDenied:
            raise
        except OSError as exc:
            errors.append(str(exc))
            continue
        for url in urls:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            try:
                payload = fetch_pdf(url)
                digest = hashlib.sha256(payload).hexdigest()
                if digest in seen_payloads:
                    continue
                text = _pdf_text(payload, url)
            except AccessDenied:
                raise
            except TenderPdfWithoutText as exc:
                logger.warning("%s: %s", url, exc)
                continue
            except OSError as exc:
                errors.append(f"{url}: {exc}")
                continue
            seen_payloads.add(digest)
            yield RawRecord(
                source="Магаданэлектросеть", source_url=url, source_record_id=f"magadan:{digest}",
                text=text, collected_at=datetime.now(timezone.utc),
                metadata={"protocol": {"kind": "final", "representation": "pdf"},
                          "sha256": digest},
            )
            if len(seen_payloads) >= limit:
                if errors:
                    raise OSError("Часть документов не получена — " + "; ".join(errors[:3]))
                return
    if errors:
        raise OSError("Часть документов не получена — " + "; ".join(errors[:3]))
    if not seen_payloads:
        raise OSError("На просмотренных страницах Магаданэлектросети нет итоговых PDF")


class _ZakazRFTLSAdapter(HTTPAdapter):
    def __init__(self) -> None:
        context = ssl.create_default_context(cafile=requests.certs.where())
        # Сервер не передаёт промежуточный сертификат. Цепочка должна вести к доверенному корню.
        context.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
        context.load_verify_locations(cafile=str(ZAKAZRF_INTERMEDIATE))
        self.context = context
        super().__init__()

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, pool = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True:
            pool["ssl_context"] = self.context
        return host, pool


def _zakazrf_card_url(base: str, href: str) -> str:
    url = _public_url(base, href)
    parts = urlsplit(url)
    if parts.hostname != "223etp.zakazrf.ru" or not ZAKAZRF_CARD.fullmatch(parts.path):
        return ""
    return ZAKAZRF + parts.path.rstrip("/")


def zakazrf_links(html: str) -> list[str]:
    page = BeautifulSoup(html, "html.parser")
    cards = (_zakazrf_card_url(ZAKAZRF_INDEX, anchor["href"])
             for anchor in page.select("table.orm-grid-table-registry a[href]"))
    return list(dict.fromkeys(filter(None, cards)))


def _zakazrf_record(url: str, html: str) -> RawRecord:
    page = BeautifulSoup(html, "html.parser")
    heading = page.select_one("h1")
    if heading is None or not _text(heading) or page.select_one(".orm-details-view-row") is None:
        raise OSError(f"{url}: карточка закупки не распознана")
    title = _text(heading)
    fields = {}
    for row in page.select(".orm-details-view-row"):
        columns = row.select(":scope > .orm-details-view-col")
        if len(columns) == 2:
            label, value = map(_text, columns)
            if label in ZAKAZRF_FIELDS and value:
                fields.setdefault(label, value)

    docs = []
    for row in page.select("#orm_update_HistoryFiles tr"):
        cells = [_text(cell) for cell in row.find_all("td", recursive=False)]
        if len(cells) >= 3 and (FINAL_LABEL.search(cells[1]) or CANCELLATION_LABEL.search(cells[1])):
            docs.append({"title": cells[1], "publication_label": cells[2]})
    lines = [title, *(f"{label}: {value}" for label, value in fields.items()),
             *(f'{doc["title"]} — {doc["publication_label"]}' for doc in docs)]
    return RawRecord(
        source="ZakazRF 223-ФЗ", source_url=url, source_record_id="zakazrf:" + url.rsplit("/", 1)[-1],
        text="\n".join(lines), collected_at=datetime.now(timezone.utc),
        metadata={"protocol": {"representation": "structured"},
                  "notice": {ZAKAZRF_FIELDS[label]: value for label, value in fields.items()},
                  "listed_decisions": docs},
    )


def collect_zakazrf(
    *, limit: int = 10, card_urls: Iterable[str] = (), fetch: Callable[[str], str] | None = None,
) -> Iterator[RawRecord]:
    if fetch is None:
        with PublicFetcher(ZAKAZRF) as client:
            client.session.mount(ZAKAZRF + "/", _ZakazRFTLSAdapter())
            yield from collect_zakazrf(limit=limit, card_urls=card_urls, fetch=client.get)
        return

    cards = []
    for href in card_urls:
        url = _zakazrf_card_url(ZAKAZRF_INDEX, href)
        if not url:
            raise ValueError("Допустимы только публичные ссылки на карточки ZakazRF")
        cards.append(url)
    if not cards:
        cards = zakazrf_links(fetch(ZAKAZRF_INDEX))
        if not cards:
            raise OSError("В публичном каталоге ZakazRF нет ссылок на закупки")

    errors = []
    for url in list(dict.fromkeys(cards))[:limit]:
        try:
            yield _zakazrf_record(url, fetch(url))
        except AccessDenied:
            raise
        except OSError as exc:
            errors.append(str(exc))
    if errors:
        raise OSError("Часть карточек не получена — " + "; ".join(errors[:3]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("magadan", "zakazrf"), required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--card-url", action="append", default=[], help="Публичная карточка ZakazRF, можно повторить")
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit должен быть от 1 до 100")
    if args.card_url and args.source != "zakazrf":
        parser.error("--card-url доступен для zakazrf")
    records = (collect_magadan(limit=args.limit) if args.source == "magadan"
               else collect_zakazrf(limit=args.limit, card_urls=args.card_url))
    count = 0
    try:
        for record in records:
            print(record.model_dump_json())
            count += 1
    except (OSError, ValueError) as exc:
        print(f"{exc}. Получено записей: {count}", file=sys.stderr)
        return 1
    print(f"Получено записей: {count}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
