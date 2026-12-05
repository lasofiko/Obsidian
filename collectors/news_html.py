"""Выделение основного текста из публичных HTML-страниц."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
BLOCK = frozenset("article div section h1 h2 h3 p li ul ol blockquote br figure figcaption tr".split())
SKIP = frozenset("script style template noscript nav header footer aside form button svg iframe figcaption".split())
NOISE = frozenset({
    "breadcrumbs", "social", "socials", "share", "share-buttons", "related", "news-related",
    "news-detail__share", "article__share", "article__author", "cookie", "subscribe",
})


@dataclass(slots=True)
class Element:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    parent: "Element | None" = field(default=None, repr=False)
    children: list["Element | str"] = field(default_factory=list)

    def elements(self) -> Iterator["Element"]:
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(child for child in reversed(node.children) if isinstance(child, Element))

    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())


class Page(HTMLParser):
    def __init__(self, value: str):
        super().__init__(convert_charrefs=True)
        self.root = Element("")
        self.stack = [self.root]
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"p", "li"} and self.stack[-1].tag == tag:
            self.stack.pop()
        parent = self.stack[-1]
        node = Element(tag, dict(attrs), parent)
        parent.children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def readable(node: Element) -> str:
    parts = []
    stack: list[Element | str] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        if (item.tag in SKIP or item.classes() & NOISE or "hidden" in item.attrs
                or item.attrs.get("aria-hidden") == "true"):
            continue
        if item.tag in BLOCK:
            parts.append("\n")
            stack.append("\n")
        stack.extend(reversed(item.children))
    lines = (" ".join(line.split()) for line in "".join(parts).splitlines())
    return "\n\n".join(line for line in lines if line)


def _article_schema(page: Page) -> str:
    for node in page.root.elements():
        if node.tag != "script" or node.attrs.get("type") != "application/ld+json":
            continue
        try:
            value = json.loads("".join(child for child in node.children if isinstance(child, str)))
        except ValueError:
            continue
        queue = value if isinstance(value, list) else [value]
        for item in queue:
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph")
            if isinstance(graph, list):
                queue.extend(graph)
            body = item.get("articleBody")
            if isinstance(body, str) and body.strip():
                return readable(Page(body).root) if re.search(r"<\w", body) else body.strip()
    return ""


def article_text(page: Page, body_classes: frozenset[str], *, paragraph_fallback: bool) -> str:
    nodes = list(page.root.elements())
    title = next((readable(node) for node in nodes if node.tag == "h1" and readable(node)), "")
    if not title:
        raise ValueError("нет заголовка статьи")

    for nodes_to_try in (
        (node for node in nodes if node.classes() & body_classes),
        (node for node in nodes if node.attrs.get("itemprop") == "articleBody"),
    ):
        for node in nodes_to_try:
            body = _body_without_heading(readable(node), title)
            if _has_article(body):
                return f"{title}\n\n{body}"
    schema_body = _body_without_heading(_article_schema(page), title)
    if _has_article(schema_body):
        return f"{title}\n\n{schema_body}"

    if paragraph_fallback:
        for section in (node for node in nodes if node.tag == "article"):
            body = _paragraphs(section, title)
            if _has_article(body):
                return f"{title}\n\n{body}"
        heading = next(node for node in nodes if node.tag == "h1" and readable(node) == title)
        section = heading.parent
        while section and section.tag not in ("html", "body", ""):
            # Не извлекаем весь сайт. Ищем ближайший блок заголовка с абзацами.
            if sum(node.tag == "h1" for node in section.elements()) == 1:
                body = _paragraphs(section, title)
                if _has_article(body):
                    return f"{title}\n\n{body}"
            section = section.parent
    raise ValueError("не найдено тело статьи")


def _has_article(text: str) -> bool:
    return len(text.split()) >= 12


def _body_without_heading(text: str, title: str) -> str:
    return text.removeprefix(title + "\n\n").strip() if text != title else ""


def _paragraphs(section: Element, title: str) -> str:
    paragraphs = []
    stack = [section]
    while stack:
        node = stack.pop()
        if node.tag in SKIP or node.classes() & NOISE or "hidden" in node.attrs:
            continue
        if node.tag in {"p", "blockquote"}:
            text = readable(node)
            if text and text != title:
                paragraphs.append(text)
            continue
        stack.extend(child for child in reversed(node.children) if isinstance(child, Element))
    return "\n\n".join(paragraphs)
