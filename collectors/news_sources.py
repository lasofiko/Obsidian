"""Публичные ленты и извлечение текста новостей."""

import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit, urlunsplit

SOURCES = {
    "frp": ("ФРП", "https://frprf.ru/", r"/press-tsentr/novosti/[^/]+/?$"),
    "msp": (
        "Корпорация МСП",
        "https://www.corpmsp.ru/",
        r"/about/press/news/[^/]+/[^/]+/?$",
    ),
    "vedomosti": (
        "Ведомости",
        "https://www.vedomosti.ru/rss/rubric/business",
        None,
    ),
    "rbc": ("РБК", "https://www.rbc.ru/short_news", None),
    "ria": ("РИА Новости", "https://ria.ru/export/rss2/index.xml", None),
}

RBC_ARTICLE = r"/(?:[^/]+/\d{2}/\d{2}/\d{4}/|rbcfreenews/)[0-9a-f]{24}/?$"

RIA_ARTICLE = r"/\d{8}/[^/]+-\d+\.html/?$"

LISTINGS = {
    "rbc": [
        ("https://www.rbc.ru/short_news", RBC_ARTICLE),
        ("https://rssexport.rbc.ru/rbcnews/news/30/full.rss", None),
    ],
    "ria": [
        ("https://ria.ru/export/rss2/index.xml", None),
        ("https://ria.ru/lenta/", RIA_ARTICLE),
    ],
}

LISTINGS.update(
    {
        "frp": [
            (SOURCES["frp"][1], SOURCES["frp"][2]),
            ("https://frprf.ru/press-tsentr/novosti/", SOURCES["frp"][2]),
        ],
        "msp": [(SOURCES["msp"][1], SOURCES["msp"][2])],
        "vedomosti": [(SOURCES["vedomosti"][1], None)],
    }
)

AGENT = "CompanyNewsTest/1.0"

MIN_BODY = 200
ARTICLE_SELECTORS = {
    "retail": ".contain___content",
    "krdv": ".detail-content",
    "mosreg": ".news-detail__text, .news-item-content, .article__content, article",
    "abireg": ".article-body",
    "kaluga": ".media-content__news-detail, .news-detail__text, .article-content, .text",
    "lipetsk": ".news-detail__wrap .text-content",
    "realnoevremya": ".detailCont article",
    "bashinform": "main [class*='font-serif'], article",
    "perm": "#material .full-text",
    "chelyabinsk": ".news-item__content",
    "air_nso": ".news-item__description",
    "ksonline": ".td-post-content",
    "kuban": ".news-detail__article .article-content",
}
ARTICLE_TITLES = {
    "air_nso": ".news-item__title",
    "kaluga": ".media-content__news-detail h2, .news-detail__title, article h2",
}
SECTION_TITLES = {"новости", "новости и события", "медиа", "пресс-центр"}

def clean(text):
    return " ".join(html_lib.unescape(text).split())

def canonical(url):
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    return urlunsplit((p.scheme, p.netloc, p.path or "/", "", ""))

def domain(url):
    return (urlsplit(url).hostname or "").removeprefix("www.").lower()

def is_rbc(url):
    host = domain(url)
    return host == "rbc.ru" or host.endswith(".rbc.ru")

def is_ria(url):
    host = domain(url)
    return host == "ria.ru" or host.endswith(".ria.ru")

def same_source(url, base):
    return (
        domain(url) == domain(base)
        or (is_rbc(url) and is_rbc(base))
        or (is_ria(url) and is_ria(base))
    )

def article_url(url):
    pattern = (
        RBC_ARTICLE if is_rbc(url) else RIA_ARTICLE if is_ria(url) else None
    )
    return bool(pattern and re.fullmatch(pattern, urlsplit(url).path))

def html_links(html, base, pattern):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    urls = []
    for link in soup.select("a[href]"):
        url = canonical(urljoin(base, link["href"]))
        if (
            url
            and same_source(url, base)
            and re.fullmatch(pattern, urlsplit(url).path)
        ):
            urls.append(url)
    return list(dict.fromkeys(urls))

def rss_links(xml, base):
    root = ET.fromstring(xml)
    if root.tag.split("}")[-1] not in ("rss", "feed", "RDF"):
        raise ValueError("Ответ не является RSS/Atom")
    urls = []
    for item in root.iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        for link in item:
            if (
                link.tag.split("}")[-1] != "link"
                or link.get("rel", "alternate") != "alternate"
            ):
                continue
            url = canonical(urljoin(base, link.get("href") or link.text or ""))
            if (
                url
                and same_source(url, base)
                and url != canonical(base)
                and (not (is_rbc(base) or is_ria(base)) or article_url(url))
            ):
                urls.append(url)
                break
    return list(dict.fromkeys(urls))

def json_objects(value):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from json_objects(v)
    elif isinstance(value, list):
        for v in value:
            yield from json_objects(v)

def parse_article(html, source=None):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    # Не сохраняем заглушки доступа, даже если сервер вернул HTTP 200.
    page_title = (
        clean(soup.title.get_text(" ", strip=True)) if soup.title else ""
    )
    if re.search(
        r"access denied|just a moment|captcha|проверка браузера|доступ запрещ[её]н",
        page_title,
        re.I,
    ):
        raise ValueError("Страница проверки доступа вместо статьи")
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue
        for obj in json_objects(data):
            body = obj.get("articleBody")
            title = obj.get("headline")
            if (
                isinstance(body, str)
                and isinstance(title, str)
                and len(clean(body)) >= MIN_BODY
            ):
                return clean(title), "\n\n".join(
                    clean(p) for p in body.splitlines() if clean(p)
                )

    for node in soup.select(
        'script, style, noscript, nav, header, footer, aside, form, iframe, [role="navigation"], [class*="related"], [class*="share"], [class*="cookie"], [class*="recommend"]'
    ):
        if node.parent is not None and not node.find("h1"):
            node.decompose()
    h1 = soup.find("h1")
    og = soup.find("meta", property="og:title")
    specific_title = soup.select_one(ARTICLE_TITLES[source]) if source in ARTICLE_TITLES else None
    title = next((value for value in (
        clean(specific_title.get_text(" ", strip=True)) if specific_title else "",
        clean(h1.get_text(" ", strip=True)) if h1 else "",
        clean(og.get("content", "")) if og else "",
        page_title,
    ) if value and (source != "kaluga" or value.casefold() not in SECTION_TITLES)), "")
    if not title:
        raise ValueError("Заголовок статьи не найден")
    if re.search(
        r"access denied|captcha|доступ запрещ[её]н|подтвердите, что вы не робот",
        title,
        re.I,
    ):
        raise ValueError("Страница проверки доступа вместо статьи")

    def paragraphs(node):
        parts = []
        for p in node.select("p"):
            text = clean(p.get_text(" ", strip=True))
            if (
                len(text) >= 20
                and text != title
                and not re.match(
                    r"^(?:источник:|фото:|подписывайтесь|все новости)",
                    text,
                    re.I,
                )
            ):
                parts.append(text)
        return "\n\n".join(parts)

    # На сайте МСП текст может быть набором div и br, а не p.
    # Берём последовательность блоков после h1 до навигации по новостям.
    if source == "msp" and h1:
        body = msp_body(h1)
        if len(body) >= MIN_BODY:
            return title, body

    if source == "ria":
        blocks = soup.select(
            ".article__body .article__text, .article__body .article__quote, .article__body .article__list"
        )
        if not blocks:
            blocks = soup.select(".article__text")
        body = "\n\n".join(
            dict.fromkeys(
                clean(node.get_text(" ", strip=True))
                for node in blocks
                if clean(node.get_text(" ", strip=True))
            )
        )
        if len(body) >= MIN_BODY:
            return title, body

    if source == "kommersant":
        blocks = soup.select(".article_text_wrapper .doc-content__text-block")
        body = "\n\n".join(clean(node.get_text(" ", strip=True)) for node in blocks)
        if not blocks:
            body = max((paragraphs(node) for node in soup.select(".doc__body, .doc__body-text")),
                       key=len, default="")
        if len(body) >= MIN_BODY:
            return title, body
        raise ValueError("Основной текст региональной статьи не найден или слишком короткий")

    # Сначала узкие контейнеры основного текста; затем более общие.
    for selector in (
        '[itemprop="articleBody"]',
        ARTICLE_SELECTORS.get(source),
        ".article-body, .article__body, .article-content, .article__content, .news-detail, .news-detail__text, .news-text, .news__text, .news-content, .news__content, .article__text, .article__text__overview, .article__text__body",
        "article",
    ):
        if not selector:
            continue
        bodies = [paragraphs(node) for node in soup.select(selector)]
        body = max(bodies, key=len, default="")
        if len(body) >= MIN_BODY:
            return title, body
    if h1:
        # Ближайший контейнер заголовка, включающий основной текст.
        for node in h1.parents:
            if node.name in ("body", "html", "[document]"):
                break
            body = paragraphs(node)
            if len(body) >= MIN_BODY:
                return title, body
    raise ValueError(
        "Основной текст не найден или слишком короткий; нужна настройка селектора"
    )

def msp_body(h1):
    from bs4 import NavigableString, Tag

    parts, current = [], []
    blocks = {
        "div",
        "p",
        "br",
        "section",
        "li",
        "blockquote",
        "h2",
        "h3",
        "article",
    }
    stop = re.compile(
        r"^(?:предыдущая новость|следующая новость|все новости|назад к новостям|нашли ошибку|малому и среднему бизнесу|поделиться(?: новостью)?|подписаться)(?:[.!:… ]|$)",
        re.I,
    )
    date_line = re.compile(r"^\d{2}\.\d{2}\.\d{4}(?:\s|$)")

    def flush():
        value = clean(" ".join(current))
        current.clear()
        if value and not date_line.match(value):
            parts.append(value)

    for node in h1.next_elements:
        if h1 in node.parents:
            continue
        if isinstance(node, Tag):
            if node.name in ("footer", "nav", "h1", "form"):
                break
            if node.name in blocks:
                flush()
        elif isinstance(node, NavigableString):
            if type(node) is not NavigableString:
                continue
            value = clean(str(node))
            if stop.match(value):
                break
            if value:
                current.append(value)
    flush()
    return "\n\n".join(parts)
