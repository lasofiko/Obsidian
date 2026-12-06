import os
import ssl
import unittest
from unittest.mock import patch

import requests

from backend.processing import legacy_document
from collectors import procurement_sources as sources, tenders
from collectors.public_http import PublicFetcher
from ml.extractor import extract_candidate

MAGADAN_PDF = "https://s3.regru.cloud/oaomes/iblock/abc/result.pdf"
MAGADAN_PDF_ALIAS = "https://oaomes.s3.regru.cloud/iblock/abc/result.pdf"
ZAKAZRF_CARD = sources.ZAKAZRF + "/NotificationEX/id/506363"
ZAKAZRF_CARD_HTML = """
<h1>Закупка вх.№ 506363</h1>
<div class="orm-details-view-row"><div class="orm-details-view-col">Статус закупки</div>
    <div class="orm-details-view-col">Опубликовано в ЕИС</div></div>
<div class="orm-details-view-row"><div class="orm-details-view-col">Номер извещения</div>
    <div class="orm-details-view-col">32616440760</div></div>
<div class="orm-details-view-row"><div class="orm-details-view-col">Начальная цена</div>
    <div class="orm-details-view-col">22 872 933,56</div></div>
<div class="orm-details-view-row"><div class="orm-details-view-col">ИНН</div>
    <div class="orm-details-view-col">1655018018</div></div>
<div id="orm_update_HistoryFiles"><table>
  <tr><td><a href="/File/before">Протокол рассмотрения</a></td><td>Протокол рассмотрения</td>
      <td>16.10.2026 10:16:04 (МСК)</td></tr>
  <tr><td><a href="/File/blocked">Протокол подведения итогов.html</a></td><td>Протокол подведения итогов</td>
      <td>20.10.2026 16:27:21 (МСК)</td></tr>
</table></div>
"""


class ProcurementSourcesTest(unittest.TestCase):
    def test_magadan_uses_the_final_attachment_and_deduplicates_content(self):
        current = '<p>Извещения без итоговых документов</p>'
        archive = f"""
        <div class="trade-files"><div class="subfiles">
          <a href="{MAGADAN_PDF}">Протокол подведения итогов</a>
          <a href="{MAGADAN_PDF_ALIAS}">Протокол итог</a>
          <a href="https://oaomes.s3.regru.cloud/iblock/abc/proposals.pdf">Протокол рассмотрения</a>
          <a href="https://s3.regru.cloud/another/iblock/abc/result.pdf">Протокол подведения итогов</a>
          <a href="https://outside.test/iblock/abc/result.pdf">Протокол подведения итогов</a>
        </div></div>
        """
        pages = {sources.MAGADAN_CURRENT: current, sources.MAGADAN_ARCHIVE: archive}
        with patch.object(tenders, "_pdf_text", return_value="Дословный текст протокола") as pdf_text:
            first, = sources.collect_magadan(pages=1, fetch=pages.__getitem__, fetch_pdf=lambda _: b"same pdf")
            second, = sources.collect_magadan(pages=1, fetch=pages.__getitem__, fetch_pdf=lambda _: b"same pdf")
        self.assertEqual(pdf_text.call_count, 2)
        self.assertEqual(first.source_record_id, second.source_record_id)
        self.assertEqual(first.model_dump(exclude={"collected_at"}), second.model_dump(exclude={"collected_at"}))
        self.assertEqual(str(first.source_url), MAGADAN_PDF)
        self.assertEqual(first.text, "Дословный текст протокола")
        self.assertEqual(first.metadata["protocol"], {"kind": "final", "representation": "pdf"})
        self.assertIsNone(first.inn)

    def test_magadan_errors_when_a_listed_protocol_cannot_be_read(self):
        page = f'<div class="trade-files"><div class="subfiles"><a href="{MAGADAN_PDF}">Протокол итог</a></div></div>'

        def unavailable(_):
            raise OSError("источник недоступен")

        with self.assertRaisesRegex(OSError, "источник недоступен"):
            list(sources.collect_magadan(pages=1, fetch=lambda _: page, fetch_pdf=unavailable))

    def test_magadan_skips_scan_and_returns_the_next_text_pdf(self):
        scanned = "https://s3.regru.cloud/oaomes/iblock/abc/scan.pdf"
        page = f"""<div class="trade-files"><div class="subfiles">
            <a href="{scanned}">Протокол подведения итогов</a>
            <a href="{MAGADAN_PDF}">Протокол подведения итогов</a>
        </div></div>"""
        with patch.object(tenders, "_pdf_text", side_effect=[tenders.TenderPdfWithoutText(), "Текст протокола"]):
            record, = sources.collect_magadan(limit=1, fetch=lambda _: page, fetch_pdf=lambda url: url.encode())
        self.assertEqual(str(record.source_url), MAGADAN_PDF)

    def test_magadan_is_available_through_existing_worker_entrypoint(self):
        with patch.dict(os.environ, {"TENDER_SOURCE": "magadan"}), patch.object(sources, "collect_magadan") as collector:
            collector.return_value = iter(())
            self.assertEqual(list(tenders.collect_documents()), [])
            collector.assert_called_once_with()

    def test_worker_still_collects_magadan_when_primary_source_is_unavailable(self):
        with patch.dict(os.environ, {"TENDER_SOURCE": "gosplan", "TENDER_MAGADAN_ENABLED": "1"}), \
                patch.object(tenders, "_primary_documents", side_effect=OSError("основной источник недоступен")), \
                patch.object(sources, "collect_magadan", return_value=iter(["magadan"])) as extra:
            batch = tenders.collect_documents()
            self.assertEqual(next(batch), "magadan")
            with self.assertRaisesRegex(OSError, "основной источник недоступен"):
                next(batch)
        extra.assert_called_once_with()

    def test_zakazrf_keeps_only_public_card_metadata_without_requesting_attachments(self):
        index = """<table class="orm-grid-table-registry"><tr><td>
        <a href="/NotificationEX/id/506363">Закупка</a>
        <a href="/NotificationEX/id/506363?_orm_IsReload=1">Открыть</a>
        <a href="https://outside.test/NotificationEX/id/504687">Чужая карточка</a>
        </td></tr></table>"""
        pages = {sources.ZAKAZRF_INDEX: index, ZAKAZRF_CARD: ZAKAZRF_CARD_HTML}
        with patch.object(sources, "PublicFetcher") as fetcher:
            fetch = fetcher.return_value.__enter__.return_value.get
            fetch.side_effect = pages.__getitem__
            record, = sources.collect_zakazrf()
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [sources.ZAKAZRF_INDEX, ZAKAZRF_CARD])
        self.assertEqual(record.source_record_id, "zakazrf:506363")
        self.assertIn("20.10.2026", record.text)
        self.assertEqual(record.metadata["notice"], {
            "purchase_number": "32616440760", "initial_price": "22 872 933,56",
            "notice_status": "Опубликовано в ЕИС",
        })
        self.assertNotIn("1655018018", record.text)
        self.assertNotIn("Протокол рассмотрения", record.text)
        self.assertIsNone(record.inn)
        with patch("ml.extractor.classify_protocol", side_effect=AssertionError("Модель вызвана")):
            candidate = extract_candidate(legacy_document(record))
        self.assertEqual(candidate.status, "unverified")
        self.assertIn("нужен оригинал протокола", candidate.reason)

    def test_zakazrf_accepts_an_explicit_card_and_rejects_non_card_urls(self):
        record, = sources.collect_zakazrf(card_urls=[ZAKAZRF_CARD], fetch=lambda url: ZAKAZRF_CARD_HTML)
        self.assertEqual(str(record.source_url), ZAKAZRF_CARD)
        for url in (sources.ZAKAZRF + "/File/guide", "https://other.test/NotificationEX/id/1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                list(sources.collect_zakazrf(card_urls=[url], fetch=lambda _: self.fail("HTTP не нужен")))

    def test_zakazrf_tls_requires_host_and_full_certificate_chain(self):
        adapter = sources._ZakazRFTLSAdapter()
        self.addCleanup(adapter.close)
        request = requests.Request("GET", ZAKAZRF_CARD).prepare()
        _, pool = adapter.build_connection_pool_key_attributes(request, True)
        context = pool["ssl_context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertFalse(context.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0))
        _, custom_pool = adapter.build_connection_pool_key_attributes(request, "/custom/roots.pem")
        self.assertNotIn("ssl_context", custom_pool)

    def test_public_fetcher_reads_robots_with_utf8_bom(self):
        with PublicFetcher(sources.ZAKAZRF) as fetcher, patch.object(fetcher, "_request") as fetch:
            fetch.return_value = (200, None, "\ufeffUser-agent: *\r\nDisallow: /File/\r\n")
            with self.assertRaisesRegex(OSError, "запрещено robots.txt"):
                fetcher.get(sources.ZAKAZRF + "/File/proof")
            fetch.assert_called_once_with(sources.ZAKAZRF + "/robots.txt")
