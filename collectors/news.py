"""Поток новой корпоративной прессы. Запуск: python -m collectors.news --help."""

import argparse
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

from backend.models.contracts import RawDocument
from backend.models.event import Source
from collectors.news_html import Page, article_text
from collectors import news_sources as reference
from collectors.news_storage import RawNews, archive_rows, news_lock, prepare_archive_append
from collectors.public_http import AccessDenied, PublicFetcher

logger = logging.getLogger(__name__)
Fetch = Callable[[str], str]


@dataclass(frozen=True)
class NewsSource:
    key: str
    name: str
    origin: str
    prefix: str
    page_key: str
    body_classes: frozenset[str]
    paragraph_fallback: bool = False
    article_pattern: str | None = None
    listing_link_class: str | None = None
    trailing_slash: bool = True

    @property
    def hosts(self) -> frozenset[str]:
        host = urlsplit(self.origin).hostname.removeprefix("www.")
        return frozenset({host, f"www.{host}"})

    def page_url(self, page: int) -> str:
        suffix = "" if page == 1 else f"?{self.page_key}={page}"
        return self.origin + self.prefix + suffix

    @property
    def reference_key(self):
        return "msp" if self.key == "corpmsp" else self.key

    @property
    def feed_only(self):
        return self.key in {"rbc", "ria", "vedomosti"}

    def article_url(self, href: str) -> str | None:
        try:
            url = urlsplit(urljoin(self.page_url(1), href))
            if url.scheme != "https" or url.username or url.password or url.port is not None:
                return None
        except ValueError:
            return None
        value = urlunsplit(("https", url.netloc, url.path, "", ""))
        if not reference.same_source(value, self.origin):
            return None
        if self.feed_only:
            if self.key in {"rbc", "ria"}:
                return value if reference.article_url(value) else None
            return value if re.fullmatch(r"/[^/]+/(?:articles|news)/.+", url.path) else None
        pattern = self.article_pattern or reference.SOURCES[self.reference_key][2]
        if not re.fullmatch(pattern, url.path):
            return None
        return self.origin + url.path.rstrip("/") + ("/" if self.trailing_slash else "")

    def document_id(self, url: str) -> str:
        identity = hashlib.sha256(url.encode()).hexdigest()
        return f"news:{self.key}:{identity}"


SOURCES = {
    item.key: item for item in (
        NewsSource(
            "corpmsp", "Корпорация МСП", "https://www.corpmsp.ru",
            "/about/press/news/novosti-korporatsii/", "PAGEN_2", frozenset({"text-news"}),
        ),
        NewsSource(
            "frp", "Фонд развития промышленности", "https://frprf.ru",
            "/press-tsentr/novosti/", "PAGEN_1",
            frozenset({"news-detail__text", "news-detail-text", "news__detail-text", "article__text"}),
            paragraph_fallback=True,
        ),
        NewsSource("rbc", "РБК", "https://www.rbc.ru", "/", "", frozenset()),
        NewsSource("ria", "РИА Новости", "https://ria.ru", "/", "", frozenset()),
        NewsSource("vedomosti", "Ведомости", "https://www.vedomosti.ru", "/", "", frozenset()),
    )
}
SOURCES.update({
    source.key: source for source in (
        NewsSource("retail", "Retail.ru", "https://www.retail.ru",
                   "/news/", "", frozenset(), article_pattern=r"/news/[^/]+-\d+/?$",
                   listing_link_class="news-card__title"),
        NewsSource("krdv", "КРДВ", "https://erdc.ru",
                   "/news/", "PAGEN_1", frozenset(), article_pattern=r"/news/[^/]+/?$",
                   listing_link_class="news-item__title"),
        NewsSource("mosreg", "Мининвест Московской области", "https://mii.mosreg.ru",
                   "/sobytiya/novosti-ministerstva", "", frozenset(),
                   article_pattern=r"/sobytiya/novosti-ministerstva/[^/]+/?$", trailing_slash=False),
        NewsSource("kommersant", "Коммерсантъ — Нижний Новгород", "https://www.kommersant.ru",
                   "/regions/52", "", frozenset(), article_pattern=r"/doc/\d+/?$",
                   listing_link_class="docs__item", trailing_slash=False),
        NewsSource("abireg", "Абирег", "https://abireg.ru",
                   "/news/", "", frozenset(), article_pattern=r"/newsitem/\d+(?:-[^/]+)?/?"),
        NewsSource("kaluga", "Инвестпортал Калужской области", "https://www.investkaluga.com",
                   "/media/news/", "", frozenset(), article_pattern=r"/media/news/[^/]+/?",
                   listing_link_class="post"),
        NewsSource("lipetsk", "ОЭЗ «Липецк»", "https://www.sezlipetsk.ru",
                   "/news/", "page", frozenset(),
                   article_pattern=r"/news/(?:[a-z-]+/)?[a-z0-9]+(?:-[a-z0-9]+){2,}/?",
                   listing_link_class="news-item"),
        NewsSource("realnoevremya", "Реальное время — бизнес", "https://realnoevremya.ru",
                   "/business", "", frozenset(), article_pattern=r"/(?:news|articles)/\d+-[^/]+/?",
                   trailing_slash=False),
        NewsSource("bashinform", "Башинформ — экономика", "https://www.bashinform.ru",
                   "/rubric/economy", "", frozenset(), trailing_slash=False,
                   article_pattern=r"/news/economy/\d{4}-\d{2}-\d{2}/[^/]+-\d+/?"),
        NewsSource("perm", "Business Class — Пермь", "https://www.business-class.su",
                   "/news", "", frozenset(), trailing_slash=False, listing_link_class="material",
                   article_pattern=r"/news/\d{4}/\d{2}/\d{2}/[^/]+/?"),
        NewsSource("chelyabinsk", "Инвестпортал Челябинской области", "https://investregion174.ru",
                   "/news/", "PAGEN_2", frozenset(), article_pattern=r"/news/n-\d+/?",
                   listing_link_class="news-card"),
        NewsSource("air_nso", "Корпорация развития Новосибирской области", "https://air-nso.ru",
                   "/ru/news/", "page", frozenset(), trailing_slash=False,
                   article_pattern=r"/ru/news/(?:news-\d+|\d{4})/?"),
        NewsSource("ksonline", "Континент Сибирь", "https://ksonline.ru",
                   "/", "", frozenset(), article_pattern=r"/\d{5,}/[^/]+/?"),
        NewsSource("kuban", "Инвестпортал Краснодарского края", "https://new.investkuban.ru",
                   "/articles/", "", frozenset(), article_pattern=r"/articles/news/[^/]+/?"),
    )
})
DEFAULT_SOURCES = (
    "corpmsp", "frp", "rbc", "ria", "vedomosti", "retail", "krdv", "kommersant",
    "abireg", "kaluga", "lipetsk", "realnoevremya", "bashinform", "perm",
    "chelyabinsk", "air_nso", "ksonline", "kuban",
)


def listing(page: Page, source: NewsSource, number: int) -> tuple[tuple[str, ...], bool]:
    articles = {}
    has_next = False
    for node in page.root.elements():
        href = node.attrs.get("href")
        if node.tag not in {"a", "link"} or not href:
            continue
        if node.tag == "a" and (not source.listing_link_class or source.listing_link_class in node.classes()):
            article = source.article_url(href)
            if article:
                articles[article] = None
                continue
        try:
            url = urlsplit(urljoin(source.page_url(number), href))
        except ValueError:
            continue
        if (source.page_key and url.scheme == "https" and url.netloc in source.hosts
                and url.path.rstrip("/") == source.prefix.rstrip("/")
                and parse_qs(url.query).get(source.page_key) == [str(number + 1)]):
            has_next = True
    if not articles:
        raise OSError(f"{source.name}: в архиве не найдены ссылки на статьи")
    return tuple(articles), has_next


def _discover_feed(source, fetch, frontier):
    found = {}
    failed = []
    for address, pattern in reference.LISTINGS[source.reference_key]:
        try:
            content = fetch(address)
            urls = reference.html_links(content, address, pattern) if pattern else reference.rss_links(content, address)
        except AccessDenied:
            raise
        except (OSError, ValueError, ET.ParseError) as exc:
            failed.append(str(exc))
            continue
        urls = tuple(dict.fromkeys(url for item in urls if (url := source.article_url(item))))
        if not urls:
            failed.append(f"{address}: лента не содержит ссылок на статьи")
            continue
        hits = [index for index, url in enumerate(urls) if url in frontier]
        found.update(dict.fromkeys(urls[:hits[-1] + 1] if hits else urls))
        if not frontier or hits:
            return tuple(reversed(found)), urls[-3:]
    if not found:
        raise OSError(f"{source.name}: " + "; ".join(failed))
    logger.warning("%s: предыдущая позиция вне окна ленты; сохраняем все ещё доступные ссылки", source.name)
    return tuple(reversed(found)), tuple(found)[-3:]


def discover(
    source: NewsSource, fetch: Fetch, frontier: tuple[str, ...] = (),
    *, initial_pages: int = 1, max_pages: int = 50,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not 1 <= initial_pages <= max_pages:
        raise ValueError("нужно 1 <= initial_pages <= max_pages")
    if source.feed_only:
        return _discover_feed(source, fetch, frontier)
    discovered: dict[str, None] = {}
    signatures = set()
    newest = ()
    if source.key == "frp":
        entrypoint, pattern = reference.LISTINGS["frp"][0]
        try:
            urls = reference.html_links(fetch(entrypoint), entrypoint, pattern)
        except AccessDenied:
            raise
        except OSError:
            urls = []
        home = tuple(dict.fromkeys(url for value in urls if (url := source.article_url(value))))
        if home and (frontier or initial_pages == 1):
            newest = home[-3:]
            matches = [index for index, url in enumerate(home) if url in frontier]
            if matches or not frontier:
                visible = home[:matches[-1] + 1] if matches else home
                return tuple(reversed(visible)), newest
            discovered.update(dict.fromkeys(home))
    for number in range(1, (max_pages if frontier else initial_pages) + 1):
        try:
            articles, has_next = listing(Page(fetch(source.page_url(number))), source, number)
        except AccessDenied:
            raise
        except OSError:
            if number != 1 or frontier or source.article_pattern:
                raise
            home = reference.SOURCES[source.reference_key][1]
            articles, has_next = listing(Page(fetch(home)), source, number)
        if number == 1 and not newest:
            newest = articles[-3:]
        signature = frozenset(articles)
        if signature in signatures:
            raise OSError(f"{source.name}: архив повторяет страницу {number}")
        signatures.add(signature)
        hits = [index for index, url in enumerate(articles) if url in frontier]
        if hits:
            discovered.update(dict.fromkeys(articles[:hits[-1] + 1]))
            return tuple(reversed(discovered)), newest
        discovered.update(dict.fromkeys(articles))
        if not has_next:
            break
    if frontier and not source.page_key:
        logger.warning("%s: предыдущая позиция вне окна ленты; сохраняем все ещё доступные ссылки", source.name)
    elif frontier:
        raise OSError(f"{source.name}: предыдущая позиция не найдена в архиве, позиция сохранена")
    return tuple(reversed(discovered)), newest


def read_article(source: NewsSource, url: str, fetch: Fetch) -> RawNews:
    canonical = source.article_url(url)
    if not canonical:
        raise OSError(f"{source.name}: недопустимый адрес статьи")
    try:
        html = fetch(canonical)
        page = Page(html)
        try:
            title, body = reference.parse_article(html, source.reference_key)
            text = title + "\n\n" + body
        except ValueError as exc:
            if source.feed_only or source.article_pattern or "доступ" in str(exc):
                raise
            text = article_text(page, source.body_classes, paragraph_fallback=source.paragraph_fallback)
    except ValueError as exc:
        raise OSError(f"{canonical}: {exc}") from None
    for node in page.root.elements():
        if node.tag == "link" and "canonical" in (node.attrs.get("rel") or "").split():
            alternate = source.article_url(node.attrs["href"]) if node.attrs.get("href") else None
            if alternate:
                canonical = alternate
                break
    return RawNews(document_id=source.document_id(canonical), source=Source(name=source.name, url=canonical), text=text)


def collect_documents(source: NewsSource, *, pages: int = 1, fetch: Fetch | None = None) -> Iterator[RawDocument]:
    """Разовый сбор для общего контракта RawDocument. Постоянный курсор использует CLI."""
    if fetch is None:
        with PublicFetcher(source.origin) as client:
            yield from collect_documents(source, pages=pages, fetch=client.get)
        return
    urls, _ = discover(source, fetch, initial_pages=pages)
    for url in urls:
        yield read_article(source, url, fetch)


@dataclass
class Checkpoint:
    frontier: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()


def read_state(path: Path) -> dict[str, Checkpoint]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("состояние архива должно быть JSON-объектом")
    state = {}
    for key, entry in payload.items():
        if key not in SOURCES or not isinstance(entry, dict):
            raise ValueError("неизвестный источник или некорректное состояние")
        values = [entry.get(field) for field in ("frontier", "pending")]
        if not all(isinstance(value, list) and all(
            isinstance(url, str) and SOURCES[key].article_url(url) == url for url in value
        ) for value in values):
            raise ValueError(f"{key}: повреждён курсор архива")
        state[key] = Checkpoint(tuple(values[0]), tuple(values[1]))
    return state


def save_state(path: Path, state: dict[str, Checkpoint]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump({key: vars(value) for key, value in state.items()}, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def poll_source(source, fetch, state, persist, seen, output, *, initial_pages: int, max_pages: int) -> int:
    checkpoint = state.setdefault(source.key, Checkpoint())
    errors = 0
    try:
        urls, frontier = discover(source, fetch, checkpoint.frontier, initial_pages=initial_pages, max_pages=max_pages)
    except OSError as exc:
        logger.error("%s", exc)
        errors += 1
    else:
        checkpoint.frontier = frontier
        checkpoint.pending = tuple(dict.fromkeys((*checkpoint.pending, *urls)))
        # Ссылки должны пережить перезапуск, даже если отдельная статья пока недоступна.
        persist()

    remaining = []
    added = 0
    for index, url in enumerate(checkpoint.pending):
        if source.document_id(url) in seen:
            continue
        try:
            document = read_article(source, url, fetch)
        except AccessDenied as exc:
            logger.warning("%s", exc)
            remaining.extend(checkpoint.pending[index:])
            errors += 1
            break
        except OSError as exc:
            logger.warning("%s", exc)
            remaining.append(url)
            errors += 1
            continue
        if document.document_id in seen:
            continue
        output.write(document.model_dump_json() + "\n")
        seen.add(document.document_id)
        added += 1
    output.flush()
    os.fsync(output.fileno())
    checkpoint.pending = tuple(remaining)
    persist()
    logger.info("%s: добавлено %s, ожидают повторной загрузки %s", source.name, added, len(remaining))
    return errors


def sample_source(source, fetch, seen, output, *, limit, pages):
    added = 0
    try:
        urls, _ = discover(source, fetch, initial_pages=pages)
        for url in reversed(urls):
            if source.document_id(url) in seen:
                continue
            try:
                document = read_article(source, url, fetch)
            except AccessDenied:
                raise
            except OSError as exc:
                logger.warning("%s", exc)
                continue
            if document.document_id in seen:
                continue
            seen.add(document.document_id)
            output.write(document.model_dump_json() + "\n")
            output.flush()
            added += 1
            logger.info("%s [%s/%s] %s", source.name, added, limit, document.text.splitlines()[0])
            if added == limit:
                break
    except OSError as exc:
        logger.error("%s", exc)
    logger.info("%s: собрано %s из %s", source.name, added, limit)
    return int(added < limit)


def main(argv: list[str] | None = None, *, on_source_result: Callable[[str, bool], None] | None = None,
         wait_for_archive: bool = False) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", choices=SOURCES, help="по умолчанию основные источники")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--sample", type=int, help="разово сохранить до N статей с каждого источника")
    parser.add_argument("--initial-pages", type=int, default=1, help="число страниц при первом запуске")
    parser.add_argument("--max-pages", type=int, default=50, help="предел поиска предыдущей позиции")
    parser.add_argument("--interval", type=int, default=0, help="секунды между проходами, 0 — один проход")
    args = parser.parse_args(argv)
    if not 1 <= args.initial_pages <= args.max_pages or args.interval < 0:
        parser.error("нужно 1 <= initial-pages <= max-pages и interval >= 0")
    if args.sample is not None and (args.sample < 1 or args.interval):
        parser.error("--sample должен быть положительным и используется без --interval")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    default_output = ".cache/news-sample/news.jsonl" if args.sample else "data/processed/news.jsonl"
    output_path = (args.output or Path(default_output)).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    state_path = output_path.with_name(output_path.name + ".state.json")
    lock_path = output_path.with_name(output_path.name + ".lock")
    try:
        while True:
            with news_lock(lock_path, blocking=wait_for_archive):
                state = {} if args.sample else read_state(state_path)
                with output_path.open("a+", encoding="utf-8", errors="surrogateescape") as output:
                    output.seek(0)
                    seen = {row.document_id for row in archive_rows(output, RawNews, complete_only=False)}
                    prepare_archive_append(output)
                    errors = 0
                    for key in dict.fromkeys(args.source or DEFAULT_SOURCES):
                        source = SOURCES[key]
                        with PublicFetcher(source.origin) as client:
                            if args.sample:
                                source_errors = sample_source(source, client.get, seen, output,
                                                              limit=args.sample, pages=args.initial_pages)
                            else:
                                source_errors = poll_source(
                                    source, client.get, state, lambda: save_state(state_path, state), seen, output,
                                    initial_pages=args.initial_pages, max_pages=args.max_pages,
                                )
                        errors += source_errors
                        if on_source_result is not None:
                            on_source_result(key, not source_errors)
            if not args.interval:
                return int(bool(errors))
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
