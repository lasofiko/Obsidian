import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from backend.models.contracts import RawDocument
from collectors.news import (
    DEFAULT_SOURCES, SOURCES, Checkpoint, collect_documents, discover, poll_source, read_article, read_state,
    sample_source, save_state,
)
from collectors.public_http import AccessDenied, PublicFetcher

MSP = SOURCES["corpmsp"]
FRP = SOURCES["frp"]
BODY = "Компания открыла новую линию обработки металла и приступила к серийному выпуску деталей для российских предприятий."


def article(slug, source=MSP):
    return f"{source.origin}{source.prefix}{slug}/"


def archive(source, slugs, next_page=None):
    links = "".join(f'<a href="{source.prefix}{slug}/?utm=x">{slug}</a>' for slug in slugs)
    if next_page:
        links += f'<a href="?{source.page_key}={next_page}">{next_page}</a>'
    return f"<html><body>{links}</body></html>"


def msp_article():
    return f'<h1>Расширение производства</h1><div class="section text-news"><p>{BODY}</p><script>noise</script></div><footer>Меню</footer>'


class CollectorTest(unittest.TestCase):
    def test_extracts_each_source_and_removes_navigation(self):
        frp_page = f'<main><div><h1>Расширение производства</h1><div><p>{BODY}</p></div></div><aside>Шум</aside></main>'
        for source, value in ((MSP, msp_article()), (FRP, frp_page)):
            with self.subTest(source=source.key):
                pages = {
                    source.page_url(1): archive(source, ["prod"]), article("prod", source): value,
                    source.origin + "/": archive(source, ["prod"]),
                }
                document, = collect_documents(source, fetch=pages.__getitem__)
                self.assertEqual(document.text, "Расширение производства\n\n" + BODY)
                self.assertEqual(str(document.source.url), article("prod", source))
                self.assertEqual(document.document_id, source.document_id(article("prod", source)))

    def test_keeps_new_pages_until_checkpoint_and_stops_before_history(self):
        pages = {
            MSP.page_url(1): archive(MSP, ["new3", "new2"], 2),
            MSP.page_url(2): archive(MSP, ["new1", "old-anchor", "old-history"], 3),
        }
        found, frontier = discover(MSP, pages.__getitem__, (article("old-anchor"),))
        self.assertEqual(found, tuple(map(article, ["old-anchor", "new1", "new2", "new3"])))
        self.assertEqual(frontier, tuple(map(article, ["new3", "new2"])))

    def test_archive_limit_and_repeated_pages_report_failure(self):
        called = []

        def repeating(url):
            called.append(url)
            return archive(MSP, ["same"], len(called) + 1)

        with self.assertRaisesRegex(OSError, "повторяет страницу"):
            discover(MSP, repeating, (article("old-anchor"),))
        with self.assertRaisesRegex(OSError, "позиция не найдена"):
            discover(MSP, lambda _: archive(MSP, ["new3"], 2), (article("old-anchor"),), max_pages=1)

    def test_pending_link_survives_failure_restart_and_deduplicates_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            outpath = Path(directory) / "raw.jsonl"
            initial = {MSP.key: Checkpoint()}
            attempt = [0]

            def fetch(url):
                if url == MSP.page_url(1):
                    return archive(MSP, ["pending", "stable"])
                if url == article("pending") and attempt[0] == 0:
                    raise OSError("имитация ошибки")
                return msp_article()

            def poll():
                state = read_state(path) if path.exists() else initial
                with outpath.open("a+", encoding="utf-8") as output:
                    output.seek(0)
                    seen = {RawDocument.model_validate_json(line).document_id for line in output}
                    return poll_source(MSP, fetch, state, lambda: save_state(path, state),
                                       seen, output, initial_pages=1, max_pages=4)

            self.assertEqual(poll(), 1)
            self.assertEqual(read_state(path)[MSP.key].pending, (article("pending"),))
            attempt[0] += 1
            self.assertEqual(poll(), 0)
            self.assertEqual(poll(), 0)
            rows = [json.loads(line) for line in outpath.read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row["status"] == "new" for row in rows))
            self.assertEqual(read_state(path)[MSP.key].pending, ())

    def test_rejects_cross_site_and_normalizes_tracking(self):
        self.assertIsNone(MSP.article_url("https://elsewhere.test" + MSP.prefix + "post/"))
        self.assertIsNone(FRP.article_url(FRP.prefix + "../other/"))
        self.assertEqual(MSP.article_url(MSP.prefix + "sample?utm=x#fragment"), article("sample"))

    def test_uses_same_identity_when_publisher_names_canonical_article(self):
        canonical = article("new-address")
        html = f'<link rel="canonical" href="{canonical}">' + msp_article()
        document = read_article(MSP, article("old-address"), lambda _: html)
        self.assertEqual(str(document.source.url), canonical)
        self.assertEqual(document.document_id, MSP.document_id(canonical))

    def test_rss_fallback_on_missing_feed_and_public_window(self):
        source = SOURCES["ria"]
        url = "https://ria.ru/20261204/test-1234567890.html"

        def fetch(address):
            if address.endswith(".xml"):
                return "not XML"
            return f'<a href="{url}?utm=x">Новость</a>'

        found, frontier = discover(source, fetch, ("https://ria.ru/20261203/old-1234567890.html",))
        self.assertEqual(found, (url,))
        self.assertEqual(frontier, (url,))

    def test_new_source_routes_and_extraction(self):
        examples = {
            "retail": ("/news/novyy-magazin-285147/", "contain___content"),
            "krdv": ("/news/otkrytie-zavoda/", "detail-content"),
            "mosreg": ("/sobytiya/novosti-ministerstva/otkrytie-zavoda", "news-item-content"),
            "kommersant": ("/doc/6533205", "doc__body"),
        }
        for key, (path, body_class) in examples.items():
            with self.subTest(source=key):
                source = SOURCES[key]
                url = source.origin + path
                link_class = source.listing_link_class or ""
                landing = (f'<a class="{link_class}" href="{path}?utm=x">Новость</a>'
                           f'<a class="{link_class}" href="https://elsewhere.test{path}">Чужая новость</a>'
                           f'<a href="{source.prefix}">Рубрика</a>')
                body = f'<h1>Новая площадка</h1><div class="{body_class}"><p>{BODY} {BODY}</p></div>'
                if key == "kommersant":
                    body = ('<h1>Новая площадка</h1><div class="article_text_wrapper">'
                            f'<div class="doc-content__text-block">{BODY} {BODY}</div></div>')
                    landing += '<a class="k-link-stretched" href="/doc/9999999">Другая лента</a>'
                pages = {source.page_url(1): landing, url: body}
                document, = collect_documents(source, fetch=pages.__getitem__)
                self.assertEqual(str(document.source.url), url)
                self.assertEqual(document.text, f"Новая площадка\n\n{BODY} {BODY}")
                self.assertEqual(key in DEFAULT_SOURCES, key in {"retail", "krdv", "kommersant"})

    def test_sample_counts_only_saved_articles_and_stops_on_access_denied(self):
        source = SOURCES["retail"]
        links = "".join(f'<a class="news-card__title" href="/news/novost-{i}/">Статья {i}</a>'
                        for i in range(1, 10))
        page = f'<h1>Новая площадка</h1><div class="contain___content"><p>{BODY} {BODY}</p></div>'
        calls = []

        def fetch(url):
            calls.append(url)
            if url == source.page_url(1):
                return links
            if url.endswith("-1/"):
                return "<h1>Укороченный анонс</h1>"
            return page

        output = StringIO()
        self.assertEqual(sample_source(source, fetch, set(), output, limit=5, pages=1), 0)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 5)
        self.assertEqual([row["source"]["url"].split("-")[-1] for row in rows], ["2/", "3/", "4/", "5/", "6/"])
        self.assertTrue(all(row["status"] == "new" for row in rows))
        self.assertEqual(len(calls), 7)

        def blocked(url):
            if url.endswith("-4/"):
                raise AccessDenied("HTTP 403")
            return fetch(url)

        output = StringIO()
        self.assertEqual(sample_source(source, blocked, set(), output, limit=5, pages=1), 1)
        self.assertEqual(len(output.getvalue().splitlines()), 2)

    def test_regional_sources_use_article_routes_and_extract_body(self):
        examples = {
            "abireg": ("/newsitem/119949-belgorodskaya-kompaniya/", '<div class="article-body">{}</div>'),
            "kaluga": ("/media/news/novoe-proizvodstvo/", '<div class="media-content__news-detail">{}</div>'),
            "lipetsk": ("/news/sez/v-oez-otkryli-zavod/", '<article class="news-detail__wrap"><div class="text-content">{}</div></article>'),
            "realnoevremya": ("/news/412023-novost-biznesa", '<div class="detailCont"><article>{}</article></div>'),
            "bashinform": ("/news/economy/2026-12-04/novyy-zavod-4673423", '<main><article>{}</article></main>'),
            "perm": ("/news/2026/12/05/novyy-proekt", '<div id="material"><div class="full-text">{}</div></div>'),
            "chelyabinsk": ("/news/n-9175/", '<div class="news-item__content">{}</div>'),
            "air_nso": ("/ru/news/news-283", '<div class="news-item__description">{}</div>'),
            "ksonline": ("/628345/novyy-podryadchik/", '<div class="td-post-content">{}</div>'),
            "kuban": ("/articles/news/novoe-predpriyatie/", '<div class="news-detail__article"><article class="article-content">{}</article></div>'),
        }
        for key, (path, body_markup) in examples.items():
            with self.subTest(source=key):
                source = SOURCES[key]
                url = source.origin + path
                link_class = source.listing_link_class or ""
                landing = (
                    f'<a class="{link_class}" href="{path}?ref=feed#top">Материал</a>'
                    f'<a class="{link_class}" href="{path}">Повтор</a>'
                    f'<a class="{link_class}" href="https://elsewhere.test{path}">Чужая ссылка</a>'
                    f'<a class="{link_class}" href="{source.prefix}">Рубрика</a>'
                )
                title = "<h1>Новая площадка</h1>"
                if key == "air_nso":
                    title = '<h3 class="news-item__title">Новая площадка</h3>'
                elif key == "kaluga":
                    title = '<h1>Новости</h1><meta property="og:title" content="Новая площадка">'
                footer = "<footer><p>" + "Служебный текст нижнего меню. " * 12 + "</p></footer>"
                body = footer + title + body_markup.format(f"<p>{BODY} {BODY}</p>")
                pages = {source.page_url(1): landing, url: body}
                document, = collect_documents(source, fetch=pages.__getitem__)
                self.assertEqual(str(document.source.url), url)
                self.assertEqual(document.text, f"Новая площадка\n\n{BODY} {BODY}")
                self.assertEqual(document.document_id, source.document_id(url))
                self.assertIn(key, DEFAULT_SOURCES)

    def test_novosibirsk_pagination_finds_more_articles(self):
        source = SOURCES["air_nso"]
        pages = {
            source.page_url(1): '<a href="/ru/news/news-283">Новая новость</a><a href="?page=2">2</a>',
            source.page_url(2): '<a href="/ru/news/news-282">Предыдущая новость</a>',
        }
        urls, _ = discover(source, pages.__getitem__, initial_pages=2)
        self.assertEqual(urls, (source.origin + "/ru/news/news-282", source.origin + "/ru/news/news-283"))

    def test_robots_query_rule_does_not_forbid_clean_article_paths(self):
        base = "https://example.test"
        with PublicFetcher(base) as client:
            rules = "User-agent: *\nDisallow: /?\nDisallow: /private\n"
            with patch.object(client, "_request", return_value=(200, None, rules)) as request:
                client._check_robots(base + "/regions/52")
                with self.assertRaisesRegex(OSError, "запрещено robots"):
                    client._check_robots(base + "/?page=2")
                with self.assertRaisesRegex(OSError, "запрещено robots"):
                    client._check_robots(base + "/private")
                request.assert_called_once_with(base + "/robots.txt")


def test_main_reports_every_source_result(tmp_path):
    from collectors.news import main

    outcomes = []
    with patch("collectors.news.PublicFetcher"), patch("collectors.news.poll_source", side_effect=[2, 0]):
        result = main(
            ["--source", "corpmsp", "--source", "frp", "--output", str(tmp_path / "news.jsonl")],
            on_source_result=lambda key, ok: outcomes.append((key, ok)),
        )

    assert result == 1
    assert outcomes == [("corpmsp", False), ("frp", True)]
