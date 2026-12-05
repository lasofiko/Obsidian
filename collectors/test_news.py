import json
import tempfile
import unittest
from pathlib import Path

from backend.models.contracts import RawDocument
from collectors.news import SOURCES, Checkpoint, collect_documents, discover, poll_source, read_article, read_state, save_state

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
