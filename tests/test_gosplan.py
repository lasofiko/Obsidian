import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from collectors.gosplan import API, MOSCOW, RAD, _protocols, collect_protocol_records, protocol_records_for_purchase
from collectors.tenders import TenderRateLimited, collect_documents


NUMBER = "32615933893"
PUBLISHED = "2026-05-06T08:12:35"
SINCE = datetime(2026, 5, 6, tzinfo=MOSCOW)


def document(*, guid="protocol-id", version="1", published=PUBLISHED, kind="purchaseProtocol", **fields):
    return {"doc_type": kind, "published_at": published, "source": {
        "guid": guid, "version": version, "registrationNumber": NUMBER + "-02",
        "typeName": "Протокол заседания комиссии по подведению итогов", **fields,
    }}


def purchase(*docs):
    return {"purchase_number": NUMBER, "updated_at": max(d["published_at"] for d in docs),
            "customer": "5260200603", "object_info": "Строительство тепловой сети", "docs": list(docs)}


def index_item(data):
    return {**data, "docs": [{"doc_type": d["doc_type"], "published_at": d["published_at"]} for d in data["docs"]]}


def test_direct_lookup_checks_the_purchase_and_returns_final_and_cancellation():
    cancellation = document(guid="cancellation-id", published="2026-05-06T09:00:00",
                            kind="purchaseRejection", typeName="Протокол отмены")
    with patch("collectors.gosplan._get_json", return_value=purchase(document(), cancellation)) as get:
        records = protocol_records_for_purchase(NUMBER)
    get.assert_called_once_with(f"{API}/{NUMBER}", cache_dir=None)
    assert [record.kind for record in records] == ["final", "cancellation"]

    with patch("collectors.gosplan._get_json", return_value={"purchase_number": NUMBER + "0"}):
        with pytest.raises(OSError, match="карточка"):
            protocol_records_for_purchase(NUMBER)

    with patch("collectors.gosplan._get_json") as get:
        with pytest.raises(ValueError, match="11 цифр"):
            protocol_records_for_purchase("32615933894/other")
    get.assert_not_called()


class GosplanTest(unittest.TestCase):
    def test_discovers_revision_and_replays_cached_documents_with_same_id_and_receipt_time(self):
        first = document(procedureDate="2026-05-05T00:00:00")
        second = document(guid="revision-id", version="2", published="2026-05-06T09:00:00")
        first_state, second_state = purchase(first), purchase(first, second)
        with tempfile.TemporaryDirectory() as workdir, patch("collectors.gosplan.sleep"):
            cache = Path(workdir)
            with patch("collectors.gosplan._get_json", side_effect=[[index_item(first_state)], first_state]) as get:
                original, = collect_protocol_records(since=SINCE, cache_dir=cache)
                self.assertEqual(get.call_args_list[1].args, (f"{API}/{NUMBER}",))
            with patch("collectors.gosplan._get_json", return_value=[index_item(first_state)]) as get:
                replay, = collect_protocol_records(since=SINCE, cache_dir=cache)
                self.assertEqual(get.call_count, 1)
            self.assertEqual(original, replay)
            self.assertEqual(original.event_date.isoformat(), "2026-05-05")
            self.assertEqual(original.published_at.isoformat(), PUBLISHED + "+03:00")
            with patch("collectors.gosplan._get_json", side_effect=[[index_item(second_state)], second_state]):
                older, newer = collect_protocol_records(since=SINCE, cache_dir=cache)
            self.assertEqual(older, original)
            self.assertEqual(newer.revision, "2")
            self.assertNotEqual(newer.raw_document.document_id, original.raw_document.document_id)
            persisted = cache / "5260200603" / f"{NUMBER}.json"
            self.assertEqual(len(json.loads(persisted.read_bytes())["records"]), 2)

    def test_cancellation_has_own_identity_without_inferred_winner_or_event_date(self):
        cancelled = document(guid="cancel-id", published="2026-05-06T13:00:00",
                             typeName="Протокол отмены закупочной процедуры", procedureDate="2026-05-05T00:00:00")
        result, cancellation = _protocols(purchase(document(), cancelled), SINCE)
        self.assertEqual(result.kind, "final")
        self.assertEqual(cancellation.kind, "cancellation")
        self.assertIsNone(cancellation.event_date)
        self.assertNotEqual(result.raw_document.document_id, cancellation.raw_document.document_id)
        self.assertEqual([(p.role, p.inn) for p in cancellation.participants], [("customer", "5260200603")])

    def test_refreshes_corrected_content_with_same_document_id(self):
        original_purchase = purchase(document())
        corrected = {**original_purchase, "updated_at": "2026-05-06T09:00:00",
                     "object_info": "Реконструкция тепловой сети"}
        with tempfile.TemporaryDirectory() as workdir, patch("collectors.gosplan.sleep"):
            cache = Path(workdir)
            with patch("collectors.gosplan._get_json", side_effect=[
                [index_item(original_purchase)], original_purchase, [index_item(corrected)], corrected,
            ]):
                first, = collect_protocol_records(since=SINCE, cache_dir=cache)
                updated, = collect_protocol_records(since=SINCE, cache_dir=cache)
            self.assertEqual(first.raw_document.document_id, updated.raw_document.document_id)
            self.assertIn("Реконструкция тепловой сети", updated.raw_document.text)
            self.assertNotEqual(first.raw_document.text, updated.raw_document.text)

    def test_attachment_error_does_not_skip_other_purchases(self):
        notice = document(kind="purchaseNotice", urlVSRZ="https://tender.lot-online.ru/app/OfferCard/page?OfferCard.offerUUID=demo")
        final = document(attachments={"document": {"fileName": "итоги.docx", "url": "https://zakupki.gov.ru/example"}})
        first = purchase(notice, final)
        second = {**purchase(document(guid="second")), "purchase_number": "32615933894"}
        links = '<a value="итоги.docx" href="/etp/downloadppf?uuid=file">Итоги</a>'.encode()
        with tempfile.TemporaryDirectory() as workdir, patch("collectors.gosplan.sleep"):
            with patch("collectors.gosplan._get_json", side_effect=[[index_item(first), index_item(second)], first, second]):
                with patch("collectors.gosplan.download", side_effect=[links, b"broken DOCX"]):
                    records = collect_protocol_records(since=SINCE, cache_dir=Path(workdir))
                    self.assertEqual(next(records).purchase_number, second["purchase_number"])
                    with self.assertRaisesRegex(OSError, f"{NUMBER}: .*DOCX"):
                        next(records)

    def test_rate_limit_stops_new_details_but_keeps_cached_purchases(self):
        first = purchase(document())
        uncached = {**purchase(document(guid="uncached")), "purchase_number": "32615933894"}
        cached = {**purchase(document(guid="cached")), "purchase_number": "32615933895"}
        error = TenderRateLimited(f"{API}/{NUMBER}", datetime.now(timezone.utc) + timedelta(minutes=5), None)
        with tempfile.TemporaryDirectory() as workdir, patch("collectors.gosplan.sleep"):
            cache = Path(workdir)
            with patch("collectors.gosplan._get_json", side_effect=[[index_item(cached)], cached]):
                original, = collect_protocol_records(since=SINCE, cache_dir=cache)
            items = [index_item(state) for state in (first, uncached, cached)]
            with patch("collectors.gosplan._get_json", side_effect=[items, error]) as get:
                records = collect_protocol_records(since=SINCE, cache_dir=cache)
                self.assertEqual(next(records), original)
                with self.assertRaisesRegex(OSError, "HTTP 429"):
                    next(records)
                self.assertEqual(get.call_count, 2)

    def test_rad_document_yields_winner_only_from_decision(self):
        notice = document(kind="purchaseNotice", urlVSRZ="https://tender.lot-online.ru/app/OfferCard/page?OfferCard.offerUUID=demo")
        final = document(
            lotApplicationsList={"protocolLotApplications": {"lot": {"ordinalNumber": "1"}, "application": {
                "applicationNumber": "20", "commissionDecisionPlace": "1",
            }}},
            attachments={"document": {"fileName": "итоги.docx", "url": "https://zakupki.gov.ru/example"}},
        )
        links = '<a value="итоги.docx" href="/etp/downloadppf?uuid=file">Итоги</a>'.encode()
        text = ('Заказчик ИНН 5260200603\nПо результатам ранжировки заявок признать Победителем запроса цен:\n'
                'ООО «Победитель» ИНН/КПП 6163138013/616301001 Юридический адрес: пример')
        with patch("collectors.gosplan.download", side_effect=[links, b"docx"]), patch("collectors.gosplan._docx_text", return_value=text):
            record, = _protocols(purchase(notice, final), SINCE)
        self.assertEqual(record.raw_document.text, text)
        self.assertEqual(record.representation, "docx")
        self.assertEqual([(p.role, p.inn) for p in record.participants], [
            ("customer", "5260200603"), ("participant", None), ("winner", "6163138013"),
        ])
        without_attachment, = _protocols(purchase(final), SINCE)
        self.assertEqual(without_attachment.representation, "structured")
        self.assertFalse(any(p.role == "winner" for p in without_attachment.participants))

    def test_worker_still_consumes_raw_document(self):
        record, = _protocols(purchase(document()), SINCE)
        options = {"TENDER_SOURCE": "gosplan", "GOSPLAN_LIMIT": "12", "GOSPLAN_DETAIL_BUDGET": "2"}
        with patch.dict("os.environ", options):
            with patch("collectors.gosplan.collect_protocol_records", return_value=[record]) as collect:
                queued, = collect_documents()
        self.assertEqual(collect.call_args.kwargs["limit"], 12)
        self.assertEqual(collect.call_args.kwargs["detail_budget"], 2)
        self.assertEqual(queued.source_record_id, record.raw_document.document_id)
        self.assertEqual(queued.collected_at, record.received_at)
        self.assertEqual(queued.metadata["protocol"]["revision"], "1")
        self.assertNotIn("received_at", queued.metadata["protocol"])


def test_rad_attachment_limit_keeps_completed_purchase_and_resumes_after_retry(tmp_path, monkeypatch):
    from collectors import tenders

    completed = {**purchase(document(guid="complete")), "purchase_number": "32615933894"}
    notice = document(kind="purchaseNotice", urlVSRZ=f"{RAD}/app/OfferCard/page?OfferCard.offerUUID=demo")
    final = document(attachments={"document": {"fileName": "итоги.docx"}})
    affected = purchase(notice, final)
    items = [index_item(state) for state in (completed, affected)]
    card_html = '<a value="итоги.docx" href="/etp/downloadppf?uuid=file">Итоги</a>'.encode()
    attachment = f"{RAD}/etp/downloadppf?uuid=file"
    requests = []
    now = datetime.now(timezone.utc)
    headers = {"Retry-After": "120"}
    monkeypatch.setattr("collectors.gosplan.sleep", lambda _: None)
    monkeypatch.setattr("collectors.gosplan._docx_text", lambda *_: "Скачанный исходный протокол")

    def fetch(url, **_):
        requests.append(url)
        if url.startswith(f"{API}?"):
            return BytesIO(json.dumps(items).encode())
        if url.startswith(f"{API}/"):
            state = completed if url.endswith(completed["purchase_number"]) else affected
            return BytesIO(json.dumps(state).encode())
        if url != attachment:
            return BytesIO(card_html)
        if headers:
            raise HTTPError(url, 429, "Too Many Requests", headers, None)
        return BytesIO(b"docx")

    monkeypatch.setattr(tenders, "urlopen", fetch)
    first = collect_protocol_records(since=SINCE, cache_dir=tmp_path)
    saved = next(first)
    assert saved.purchase_number == completed["purchase_number"]
    with pytest.raises(OSError, match=r"HTTP 429 от .*downloadppf"):
        next(first)
    pause_file = tmp_path / ".http/tender.lot-online.ru.json"
    pause = json.loads(pause_file.read_bytes())
    assert (pause["url"], pause["retry_after"]) == (attachment, "120")
    assert datetime.fromisoformat(pause["retry_at"]) >= now + timedelta(seconds=120)
    purchase_file = tmp_path / "5260200603" / f"{NUMBER}.json"
    deferred = json.loads(purchase_file.read_bytes())
    assert "records" not in deferred and deferred["deferred"]["retry_at"] == pause["retry_at"]

    requests.clear()
    during_pause = collect_protocol_records(since=SINCE, cache_dir=tmp_path)
    assert next(during_pause) == saved
    with pytest.raises(OSError, match="HTTP 429"):
        next(during_pause)
    assert len(requests) == 1 and requests[0].startswith(f"{API}?")

    headers.clear()
    pause["retry_at"] = (now - timedelta(seconds=1)).isoformat()
    pause_file.write_text(json.dumps(pause))
    deferred["deferred"]["retry_at"] = pause["retry_at"]
    purchase_file.write_text(json.dumps(deferred))
    latest = {record.purchase_number: record for record in collect_protocol_records(since=SINCE, cache_dir=tmp_path)}
    cached, resumed = latest[completed["purchase_number"]], latest[NUMBER]
    assert cached == saved and resumed.representation == "docx"
    assert str(resumed.raw_document.source.url) == attachment


@pytest.mark.parametrize("retry_after", [None, "Sun, 06 Dec 2026 12:45:00 GMT"])
def test_list_rate_limit_defers_network_without_extending_pause(tmp_path, monkeypatch, retry_after):
    from collectors import tenders

    fixed = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return fixed.astimezone(tz)

    monkeypatch.setattr(tenders, "datetime", Clock)
    fetches = []

    def fetch(url, **_):
        fetches.append(url)
        headers = {"retry-after": retry_after} if retry_after else {}
        raise HTTPError(url, 429, "Too Many Requests", headers, None)

    monkeypatch.setattr(tenders, "urlopen", fetch)
    for _ in range(2):
        with pytest.raises(TenderRateLimited) as error:
            list(collect_protocol_records(since=SINCE, cache_dir=tmp_path))
        wait = timedelta(minutes=45 if retry_after else 5)
        assert error.value.retry_at == fixed + wait
        assert error.value.retry_after == retry_after
    assert len(fetches) == 1


def test_manifest_delivers_remaining_protocols_after_one_failure(tmp_path, monkeypatch):
    from collectors import tenders
    from unittest.mock import Mock

    def entry(key):
        return {"document_id": key, "source": {"name": "ETP", "url": f"https://example.test/{key}"}}

    manifest = tmp_path / "protocols.json"
    manifest.write_text(json.dumps([entry("first"), entry("second")]))
    monkeypatch.setenv("TENDER_SOURCE", "manifest")
    monkeypatch.setenv("TENDER_PROTOCOLS_FILE", str(manifest))
    monkeypatch.setattr(tenders, "_download_text", Mock(side_effect=[OSError("timeout"), "Итоговый протокол"]))
    documents = collect_documents()
    assert next(documents).document_id == "second"
    with pytest.raises(OSError, match="first"):
        next(documents)


def test_gosplan_failure_delivers_verified_manifest_bytes_before_reporting_error(tmp_path, monkeypatch):
    import hashlib
    from io import BytesIO
    from zipfile import ZipFile

    import pytest

    from collectors import gosplan, tenders

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         '<w:body><w:p><w:r><w:t>Итог закупки</w:t></w:r></w:p></w:body></w:document>')
    payload = buffer.getvalue()
    metadata = {"protocol": {"purchase_number": NUMBER}}
    manifest = tmp_path / "source.json"
    manifest.write_text(json.dumps([{"document_id": "rad-1", "source": {"name": "РАД", "url": "https://example.test/doc"},
                                    "format": "docx", "sha256": hashlib.sha256(payload).hexdigest(),
                                    "published_at": PUBLISHED + "+03:00", "metadata": metadata}]))

    def unavailable(**_):
        raise OSError("timeout")

    monkeypatch.setenv("TENDER_SOURCE", "gosplan")
    monkeypatch.setenv("TENDER_PROTOCOLS_FILE", str(manifest))
    monkeypatch.setattr(gosplan, "collect_protocol_records", unavailable)
    monkeypatch.setattr(tenders, "download", lambda _: payload)
    documents = collect_documents()
    record = next(documents)
    assert (record.text, record.metadata, record.published_at.isoformat()) == (
        "Итог закупки", metadata, PUBLISHED + "+03:00")
    with pytest.raises(OSError, match="ГосПлан недоступен"):
        next(documents)

    monkeypatch.setenv("TENDER_SOURCE", "manifest")
    monkeypatch.setattr(tenders, "download", lambda _: payload + b"mismatch")
    with pytest.raises(OSError, match="SHA-256"):
        list(collect_documents())


def test_manifest_reuses_hashed_original_without_network(tmp_path, monkeypatch):
    import hashlib
    from io import BytesIO
    from zipfile import ZipFile

    from collectors import tenders

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         '<w:body><w:p><w:r><w:t>Итог закупки</w:t></w:r></w:p></w:body></w:document>')
    payload = buffer.getvalue()
    sha = hashlib.sha256(payload).hexdigest()
    manifest = tmp_path / "protocols.json"
    manifest.write_text(json.dumps([{"document_id": "cached", "source": {"name": "РАД", "url": "https://example.test/doc"},
                                    "format": "docx", "sha256": sha, "metadata": {"protocol": {"purchase_number": NUMBER}}}]))
    originals = tmp_path / "procurement-corpus"
    originals.mkdir()
    original = originals / f"{sha}.docx"
    original.write_bytes(payload)
    monkeypatch.setenv("TENDER_SOURCE", "manifest")
    monkeypatch.setenv("TENDER_PROTOCOLS_FILE", str(manifest))
    monkeypatch.setattr(tenders, "download", lambda _: (_ for _ in ()).throw(OSError("network unavailable")))
    record, = collect_documents()
    assert record.text == "Итог закупки" and record.source_record_id == "cached"
    original.write_bytes(payload + b"corrupt")
    with pytest.raises(OSError, match="SHA-256"):
        list(collect_documents())


def test_full_catalogue_pages_and_retries_budget_backlog_after_lookback(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from collectors import gosplan

    monkeypatch.delenv("GOSPLAN_CUSTOMER", raising=False)
    monkeypatch.delenv("GOSPLAN_CLASSIFIER", raising=False)
    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    states = {
        str(number): {**purchase(document(guid=str(number))), "purchase_number": str(number)}
        for number in range(int(NUMBER), int(NUMBER) + 2)
    }
    details = []
    queries = []
    items = list(map(index_item, states.values()))

    def get_json(url, *, cache_dir):
        if "?" in url:
            params = parse_qs(urlsplit(url).query)
            queries.append(params)
            start = int(params.get("skip", ["0"])[0])
            return items[start:start + int(params["limit"][0])]
        number = url.rsplit("/", 1)[-1]
        details.append(number)
        return states[number]

    monkeypatch.setattr(gosplan, "_get_json", get_json)
    first, = collect_protocol_records(since=SINCE, limit=1, detail_budget=1, cache_dir=tmp_path)
    assert first.purchase_number == NUMBER
    assert [query["skip"] for query in queries] == [["0"], ["1"], ["2"]]
    assert all("customer" not in query and "classifier" not in query for query in queries)

    items.clear()
    second, = collect_protocol_records(since=SINCE + timedelta(days=8), limit=1, detail_budget=1, cache_dir=tmp_path)
    assert second.purchase_number == str(int(NUMBER) + 1)
    assert details == list(states)


def test_scanned_manifest_original_is_preserved_and_never_queued(tmp_path, monkeypatch):
    import hashlib

    from pypdf import PdfWriter

    from collectors import tenders

    scan = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(scan)
    payload = scan.getvalue()
    url = "https://example.test/scan.pdf"
    manifest = tmp_path / "source.json"
    manifest.write_text(json.dumps([{"document_id": "scan-1", "source": {"name": "ЕТП", "url": url}}]))
    monkeypatch.setenv("TENDER_PROTOCOLS_FILE", str(manifest))
    monkeypatch.setenv("TENDER_SOURCE", "manifest")
    monkeypatch.setenv("GOSPLAN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(tenders, "download", lambda _: payload)

    for _ in range(2):
        documents = collect_documents()
        with pytest.raises(OSError, match="OCR"):
            next(documents)

    ocr_dir = tmp_path / "cache" / "ocr"
    sha = hashlib.sha256(payload).hexdigest()
    assert (ocr_dir / f"{sha}.pdf").read_bytes() == payload
    context, = ocr_dir.glob("*.json")
    assert json.loads(context.read_bytes()) == {"document_id": "scan-1", "source_url": url, "sha256": sha}


def test_catalogue_resumes_at_page_limit_with_explicit_filters(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from collectors import gosplan

    monkeypatch.setenv("GOSPLAN_CUSTOMER", "5260200603")
    monkeypatch.setenv("GOSPLAN_CLASSIFIER", "42.11")
    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    state = purchase(document())
    queries = []

    def get_json(url, *, cache_dir):
        if "?" not in url:
            return state
        params = parse_qs(urlsplit(url).query)
        queries.append(params)
        return [] if params["skip"] == ["1"] else [index_item(state)]

    monkeypatch.setattr(gosplan, "_get_json", get_json)
    record, = collect_protocol_records(since=SINCE, limit=1, max_pages=1, cache_dir=tmp_path)
    assert record.purchase_number == NUMBER
    assert list(collect_protocol_records(since=SINCE + timedelta(days=1), limit=1, max_pages=1, cache_dir=tmp_path)) == []
    assert [query["skip"] for query in queries] == [["0"], ["1"]]
    assert queries[0]["updated_before"] == queries[1]["updated_before"]
    for query in queries:
        assert query["customer"] == ["5260200603"]
        assert query["classifier"] == ["42.11"]
        assert query["updated_after"] == [SINCE.isoformat()]


@pytest.mark.parametrize(("name", "value"), [
    ("GOSPLAN_CUSTOMER", "../"),
    ("GOSPLAN_CLASSIFIER", "42;43"),
])
def test_catalogue_rejects_malformed_filters_before_fetching(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with patch("collectors.gosplan._get_json") as fetch:
        with pytest.raises(ValueError, match=name):
            list(collect_protocol_records(since=SINCE, cache_dir=tmp_path))
    fetch.assert_not_called()


def test_detail_failure_does_not_starve_next_purchase(tmp_path, monkeypatch):
    from collectors import gosplan

    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    bad = purchase(document())
    good = {**purchase(document(guid="second")), "purchase_number": str(int(NUMBER) + 1)}
    calls = []

    def get_json(url, *, cache_dir):
        if "?" in url:
            return [index_item(bad), index_item(good)]
        number = url.rsplit("/", 1)[-1]
        calls.append(number)
        if number == NUMBER:
            raise OSError("timeout")
        return good

    monkeypatch.setattr(gosplan, "_get_json", get_json)
    with pytest.raises(OSError, match="timeout"):
        list(collect_protocol_records(since=SINCE, detail_budget=1, cache_dir=tmp_path))
    record, = collect_protocol_records(since=SINCE, detail_budget=1, cache_dir=tmp_path)
    assert record.purchase_number == good["purchase_number"]
    assert calls == [NUMBER, good["purchase_number"]]


def test_scanned_gosplan_attachment_is_archived_without_publishing_structured_fallback(tmp_path, monkeypatch):
    import hashlib

    from pypdf import PdfWriter

    from collectors import gosplan

    scan = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(scan)
    payload = scan.getvalue()
    notice = document(kind="purchaseNotice", urlVSRZ=f"{RAD}/app/OfferCard/page?OfferCard.offerUUID=demo")
    final = document(attachments={"document": {"fileName": "итоги.pdf"}})
    links = '<a value="итоги.pdf" href="/etp/downloadppf?uuid=file">Итоги</a>'.encode()

    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    with patch("collectors.gosplan._get_json", side_effect=[[index_item(purchase(notice, final))], purchase(notice, final)]):
        with patch("collectors.gosplan.download", side_effect=[links, payload]):
            with pytest.raises(OSError, match="OCR"):
                next(collect_protocol_records(since=SINCE, cache_dir=tmp_path))

    sha = hashlib.sha256(payload).hexdigest()
    ocr_dir = tmp_path / "ocr"
    assert (ocr_dir / f"{sha}.pdf").read_bytes() == payload
    context, = ocr_dir.glob("*.json")
    assert json.loads(context.read_bytes()) == {
        "document_id": "eis223:protocol-id:1",
        "source_url": f"{RAD}/etp/downloadppf?uuid=file",
        "sha256": sha,
    }


def test_production_uses_documented_header_on_catalogue_and_details_only(tmp_path, monkeypatch):
    from collectors import gosplan, tenders

    monkeypatch.setenv("GOSPLAN_ENVIRONMENT", "production")
    monkeypatch.setenv("GOSPLAN_API_KEY", "synthetic-secret")
    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    state = purchase(document())
    requests = []

    def fetch(request, **_):
        requests.append(request)
        if isinstance(request, str):
            return BytesIO(b"public original")
        payload = [index_item(state)] if "?" in request.full_url else state
        return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(tenders, "urlopen", fetch)
    record, = collect_protocol_records(since=SINCE, cache_dir=tmp_path)
    assert record.purchase_number == NUMBER
    assert tenders.download("https://tender.lot-online.ru/example", cache_dir=tmp_path) == b"public original"
    catalogue, details, attachment = requests
    for request in (catalogue, details):
        assert request.full_url.startswith("https://v2.gosplan.info/fz223/purchases")
        assert "synthetic-secret" not in request.full_url
        assert request.unredirected_hdrs.get("Apikey") == "synthetic-secret"
    assert attachment == "https://tender.lot-online.ru/example"


@pytest.mark.parametrize(("environment", "key", "variable"), [
    ("unknown", "", "GOSPLAN_ENVIRONMENT"),
    ("production", "", "GOSPLAN_API_KEY"),
])
def test_collect_rejects_bad_api_mode_before_fetching(tmp_path, monkeypatch, environment, key, variable):
    monkeypatch.setenv("GOSPLAN_ENVIRONMENT", environment)
    monkeypatch.setenv("GOSPLAN_API_KEY", key)
    with patch("collectors.gosplan._get_json") as fetch:
        with pytest.raises(ValueError, match=variable):
            list(collect_protocol_records(since=SINCE, cache_dir=tmp_path))
    fetch.assert_not_called()


def test_catalogue_collects_223_protocol_variants_from_eis_original(tmp_path, monkeypatch):
    from collectors import gosplan

    original = "https://zakupki.gov.ru/223/filestore/public/1.0/download/fz223/file.html?uid=7E242FBD883A4E038389081D0175454A"
    final = document(
        kind="purchaseProtocolSummingupZKESMBO",
        typeName="Итоговый протокол",
        attachments={"document": {"fileName": "итоги.docx", "url": original}},
    )
    state = purchase(final)
    monkeypatch.setattr(gosplan, "sleep", lambda _: None)
    with patch("collectors.gosplan._get_json", side_effect=[[index_item(state)], state]):
        with patch("collectors.gosplan.download", return_value=b"docx") as download:
            with patch("collectors.gosplan._docx_text", return_value="Оригинал итогового протокола"):
                record, = collect_protocol_records(since=SINCE, cache_dir=tmp_path)
    download.assert_called_once_with(original, cache_dir=tmp_path)
    assert record.kind == "final"
    assert record.representation == "docx"
    assert str(record.raw_document.source.url) == original


def test_official_attachment_filter_rejects_untrusted_paths_hosts_and_query():
    from collectors.gosplan import _eis_attachment

    endpoint = "zakupki.gov.ru/223/filestore/public/1.0/download/fz223/file.html"
    uid = "7E242FBD883A4E038389081D0175454A"
    assert _eis_attachment(f"https://{endpoint}?uid={uid}") == f"https://{endpoint}?uid={uid}"
    assert _eis_attachment(f"http://{endpoint}?uid={uid}") is None
    assert _eis_attachment(f"https://{endpoint}?uid={uid}&redirect=https://example.test/") is None
    assert _eis_attachment(f"https://zakupki.gov.ru@other.test/?uid={uid}") is None
    assert _eis_attachment(f"https://zakupki.gov.ru/other?uid={uid}") is None


def test_completed_catalogue_advances_next_scan_window(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from collectors import gosplan

    queries = []
    monkeypatch.setattr(gosplan, "_get_json",
                        lambda url, **_: queries.append(parse_qs(urlsplit(url).query)) or [])
    assert list(collect_protocol_records(since=SINCE, cache_dir=tmp_path)) == []
    assert list(collect_protocol_records(since=SINCE, cache_dir=tmp_path)) == []
    end = datetime.fromisoformat(queries[0]["updated_before"][0])
    assert datetime.fromisoformat(queries[1]["updated_after"][0]) == end - timedelta(seconds=1)
