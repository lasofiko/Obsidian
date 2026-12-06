"""Поиск по ИНН в публичных карточках и на страницах самой компании."""
import re
from datetime import datetime, timezone
from time import monotonic, sleep
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from collectors.contact_web import AGENT, fetch_page, fetch_robots, normalize_url
from shared.company_contacts import CompanyContact, CompanyContacts, EMAIL, social_link

_INN = re.compile(r"\bИНН(?:\s*/\s*КПП)?\s*[:№—-]?\s*([0-9]{10}(?:[0-9]{2})?)(?!\d)", re.I)
_SECTION = re.compile(r"^(contacts?|kontakty?|kontakti|rekvizity|requisites|contacts_requisites|контакты|реквизиты)(?:\.html?|\.php)?$", re.I)
_IGNORE = re.compile(r"news|article|banner|promo|share|partner|developer|vacanc|review", re.I)


class _Pages:
    """Один ограниченный по времени проход, без фонового обхода ссылок."""

    def __init__(self):
        self.deadline = monotonic() + 16
        self.policies = {}
        self.next_request = {}

    def timeout(self):
        left = self.deadline - monotonic()
        if left <= 0:
            raise TimeoutError("Время поиска истекло")
        return min(left, 4)

    def _check(self, url):
        origin = urlsplit(url).netloc
        if origin not in self.policies:
            policy = RobotFileParser()
            policy.parse(fetch_robots(url, timeout=self.timeout()).splitlines())
            self.policies[origin] = policy
        policy = self.policies[origin]
        if not policy.can_fetch(AGENT, url):
            raise OSError("Страница закрыта для сбора")
        wait = self.next_request.get(origin, 0) - monotonic()
        if wait > 0:
            if wait >= self.deadline - monotonic():
                raise TimeoutError("Сайт ограничивает частоту запросов")
            sleep(wait)
        self.next_request[origin] = monotonic() + (policy.crawl_delay(AGENT) or 0)

    def read(self, url):
        self._check(url)
        final, html = fetch_page(url, timeout=self.timeout(), check_redirect=self._check)
        soup = BeautifulSoup(html, "html.parser")
        if soup.title and re.search(r"access denied|just a moment|проверка браузера|captcha", soup.title.text, re.I):
            raise OSError("Сайт ограничил доступ")
        return final, soup


def _email(value, url):
    value = value.strip().lower()
    if len(value) <= 254 and EMAIL.fullmatch(value):
        return CompanyContact(channel="email", value=value, source_url=url)


def _directory(pages, inn, ogrn=None):
    """Только размеченные поля карточки. В подвале находятся контакты справочника."""
    if ogrn:
        url, soup = pages.read(f"https://companium.ru/id/{ogrn}")
        heading = soup.select_one("h2#contacts")
        block = heading.find_parent("section") if heading else None
        if not block:
            raise OSError("Нет раздела контактов в справочнике")
        links = []
        for heading in block.select("strong"):
            if heading.get_text(strip=True) in {"Электронная почта", "Веб-сайт"}:
                for sibling in heading.find_next_siblings(["a", "strong"]):
                    if sibling.name == "strong":
                        break
                    if sibling.has_attr("href"):
                        links.append(sibling)
    else:
        url, soup = pages.read(f"https://gororg.ru/company/{inn}/")
        links = []
        for row in soup.select(".info-row"):
            label = row.select_one(".info-label")
            if label and label.get_text(strip=True).rstrip(":").lower() in {"e-mail", "сайт"}:
                links.extend(row.select(".contact-line a[href]"))
    if not soup.title or set(_INN.findall(soup.title.get_text(" ", strip=True))) != {inn}:
        raise OSError("Справочник не подтвердил ИНН")
    emails, site = [], None
    for link in links:
        href = link["href"].strip()
        if href.lower().startswith("mailto:"):
            if contact := _email(unquote(href[7:].split("?")[0]), url):
                emails.append(contact)
        elif href.startswith(("https://", "http://")) and not site:
            try:
                site = normalize_url("https://" + href.split("://", 1)[1])
            except ValueError:
                continue
    return emails, site


def _sections(url, soup):
    """Выбираем самую короткую ссылку на контакты и на реквизиты того же сайта."""
    sections = {}
    for a in soup.select("a[href]"):
        try:
            target = normalize_url(urljoin(url, a["href"]))
            parts = urlsplit(target)
        except ValueError:
            continue
        slug = unquote(parts.path).strip("/").split("/")[-1]
        if (target == url or parts.netloc != urlsplit(url).netloc or parts.query
                or not _SECTION.fullmatch(slug)):
            continue
        key = "details" if re.search("rekv|рекв|requis", slug, re.I) else "contacts"
        if key not in sections or len(target) < len(sections[key]):
            sections[key] = target
    return list(sections.values())


def _company_page(pages, url):
    # ИНН из новости или рекламы не подтверждает связь с владельцем сайта.
    address, soup = pages.read(url)
    for node in soup.select("article, script, style, noscript, template, [hidden], [aria-hidden=true]"):
        node.decompose()
    for node in soup.select("[class], [id]"):
        if node.attrs is not None and _IGNORE.search(" ".join(node.get("class", [])) + " " + node.get("id", "")):
            node.decompose()
    return address, soup


def _site_contacts(url, soup):
    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            if contact := _email(unquote(href[7:].split("?")[0]), url):
                yield contact
        elif link := social_link(href):
            yield CompanyContact(channel=link[0], value=link[1], source_url=url)
    for token in soup.get_text(" ", strip=True).split():
        if "@" in token and (contact := _email(token.strip(".,:;()<>«»"), url)):
            yield contact


def _website(pages, url, inn):
    root, soup = _company_page(pages, url)
    documents = [(root, soup)]
    incomplete = False
    for section in _sections(root, soup):
        try:
            documents.append(_company_page(pages, section))
        except (OSError, ValueError):
            incomplete = True
    identifiers = {value for _, page in documents for value in _INN.findall(page.get_text(" ", strip=True))}
    if identifiers != {inn}:
        if not identifiers and incomplete:
            raise OSError("Не удалось получить реквизиты сайта")
        return [], "unconfirmed"
    # У общей почты в разделе контактов приоритет перед адресами филиалов на главной.
    found = [entry for address, page in documents[1:] + documents[:1] for entry in _site_contacts(address, page)]
    found.sort(key=lambda item: item.channel == "email" and
               item.value.partition("@")[0] not in {"info", "office", "contact", "hello", "mail", "sales"})
    return found, "partial" if incomplete else "ok"


def collect_contacts(inn: str, *, ogrn: str | None = None, website: str | None = None) -> CompanyContacts:
    if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", inn):
        raise ValueError("Некорректный ИНН")
    pages = _Pages()
    contacts, status = [], "ok"
    if website is not None:
        site = normalize_url(website)
        if urlsplit(site).query:
            raise ValueError("Нужна страница сайта без параметров запроса")
    else:
        site = None
        fallback = ogrn if ogrn and re.fullmatch(r"[0-9]{13}", ogrn) else None
        for identifier in ([None, fallback] if fallback else [None]):
            try:
                emails, site = _directory(pages, inn, identifier)
            except (OSError, ValueError) as exc:
                if not identifier and fallback:
                    continue
                if not contacts:
                    raise OSError("Не удалось проверить справочники") from exc
                status = "partial"
                break
            contacts.extend(emails)
            if site:
                break
    if site:
        try:
            found, status = _website(pages, site, inn)
            contacts = found + contacts
            if contacts and status == "unconfirmed":
                status = "partial"
        except (OSError, ValueError) as exc:
            if not contacts:
                if website is not None and isinstance(exc, ValueError):
                    raise
                raise OSError("Сайт компании недоступен") from exc
            status = "partial"
    # Показываем по одному адресу на канал, в первую очередь с сайта компании.
    by_channel = {}
    for item in contacts:
        by_channel.setdefault(item.channel, item)
    if not by_channel and status == "partial":
        raise OSError("Часть страниц недоступна")
    if not by_channel and status == "ok":
        status = "empty"
    ordered = [by_channel[key] for key in ("telegram", "max", "vk", "email") if key in by_channel]
    return CompanyContacts(inn=inn, status=status, checked_at=datetime.now(timezone.utc), contacts=ordered)
