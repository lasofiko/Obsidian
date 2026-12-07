import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from backend.models.contracts import RawDocument
from collectors.news_storage import RawNews
from ml.llm_adapter import ChatCompletionsAdapter, ClassificationError, GatewayError, GatewayUnavailable
from ml.news_filter import export_selection
from ml.news_parser import ARTICLE_RETRY_SECONDS, BatchReport, NewsResult, main, parse_news, process_available, run_news_batch

PLANNED = "Компания «Механика» планирует открыть новый цех в Перми."
FUNDED = "Компания «Механика» получила заём на закупку оборудования."
TITLE = "В Перми откроется цех"
DOCUMENT = RawDocument.model_validate({
    "document_id": "news:example:01", "source": {"name": "Учебная статья", "url": "https://example.test/article"},
    "text": f"{TITLE}\n\n{PLANNED}\n\n{FUNDED}",
})


def planned(**changes):
    return {
        "event_type": "production_launch", "stage": "planned", "scope": "company", "company_name": "Механика",
        "company_role": "main_company", "description": "План запуска цеха в Перми",
        "region": "Пермь", "evidence": PLANNED,
    } | changes


class NewsParserTest(unittest.TestCase):
    def test_persists_raw_news_status_after_save_and_retries_errors(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        article = RawNews.model_validate(DOCUMENT.model_dump())
        sports = article.model_copy(update={"document_id": "sports", "text": "Матч\n\nКоманды сыграли в футбол."})
        source.write_text(article.model_dump_json() + "\n" + sports.model_dump_json() + "\n", encoding="utf-8")
        model = Mock()
        model.complete_json.side_effect = [
            ClassificationError("временная ошибка модели"),
            json.dumps({"events": [planned()]}, ensure_ascii=False),
        ]
        args = ["--input", str(source), "--output", str(output)]
        with patch("ml.news_parser.model_from_environment", return_value=model), patch("ml.news_parser.time.time") as clock:
            clock.return_value = 1000
            self.assertEqual(main(args), 1)
            self.assertEqual([json.loads(line)["status"] for line in source.read_text().splitlines()], ["new", "parsed"])
            clock.return_value += ARTICLE_RETRY_SECONDS
            self.assertEqual(main(args), 0)
            self.assertEqual(main(args), 0)
        rows = [json.loads(line) for line in source.read_text().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["parsed", "parsed"])
        self.assertEqual(rows[0]["text"], DOCUMENT.text)
        self.assertEqual(len(output.read_text().splitlines()), 2)
        self.assertEqual(model.complete_json.call_count, 2)

    def test_reconciles_legacy_raw_rows_with_saved_results_on_restart(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        article = DOCUMENT.model_dump_json()
        source.write_text(article + "\n", encoding="utf-8")
        model = Mock()
        model.complete_json.return_value = '{"events":[]}'
        args = ["--input", str(source), "--output", str(output)]
        with patch("ml.news_parser.model_from_environment", return_value=model):
            self.assertEqual(main(args), 0)
            # Имитируем остановку после записи результата, до обновления старой строки.
            source.write_text(article + "\n", encoding="utf-8")
            self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(source.read_text())["status"], "parsed")
            self.assertEqual(main(["--input", str(source), "--output", str(root / "another.jsonl")]), 0)
        self.assertEqual(model.complete_json.call_count, 1)
        self.assertEqual(len(output.read_text().splitlines()), 1)

    def test_new_articles_drain_before_failed_retries_and_failures_are_bounded_by_digest(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        ids = ["bad-one", "bad-two", "good-one", "good-two", "good-three"]
        articles = [DOCUMENT.model_copy(update={"document_id": name, "text": DOCUMENT.text + f"\n{name}"}) for name in ids]
        source.write_text("".join(article.model_dump_json() + "\n" for article in articles), encoding="utf-8")
        model = Mock()
        model.complete_json.side_effect = lambda _prompt, article: json.dumps({"events": [
            planned(evidence="Не было в статье") if "bad-" in article and "исправлено" not in article else planned(),
        ]})
        def run():
            return run_news_batch(source, output, limit=3, min_score=None)

        with patch("ml.news_parser.model_from_environment", return_value=model), patch("ml.news_parser.time.time") as clock:
            clock.return_value = 1000
            self.assertEqual(run(), BatchReport(errors=2, has_ready=True, retry_at=1000 + ARTICLE_RETRY_SECONDS))
            self.assertEqual(run(), BatchReport(retry_at=1000 + ARTICLE_RETRY_SECONDS))
            self.assertEqual(model.complete_json.call_count, 5)
            clock.return_value += ARTICLE_RETRY_SECONDS
            self.assertEqual(run(), BatchReport(errors=2))
            self.assertEqual(run(), BatchReport())
            self.assertEqual(model.complete_json.call_count, 7)
            queue = [RawNews.model_validate_json(line) for line in source.read_text().splitlines()]
            queue[0] = queue[0].model_copy(update={"text": queue[0].text + " исправлено"})
            source.write_text("".join(article.model_dump_json() + "\n" for article in queue), encoding="utf-8")
            self.assertEqual(run(), BatchReport())
            with patch("ml.news_parser.PARSER_VERSION", "next"):
                model.complete_json.side_effect = None
                model.complete_json.return_value = '{"events":[]}'
                self.assertEqual(run(), BatchReport())
        saved = [NewsResult.model_validate_json(line) for line in output.read_text().splitlines()]
        self.assertEqual([result.document_id for result in saved], ["good-one", "good-two", "good-three", "bad-one", "bad-two"])
        self.assertEqual(model.complete_json.call_count, 9)

    def test_gateway_cooldown_survives_restart_and_preserves_completed_rows(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        articles = [DOCUMENT.model_copy(update={"document_id": str(i)}) for i in range(3)]
        source.write_text("".join(article.model_dump_json() + "\n" for article in articles), encoding="utf-8")
        model = Mock()
        model.complete_json.side_effect = ['{"events":[]}', GatewayError(429, "ограничение", retry_after=120),
                                           '{"events":[]}', '{"events":[]}']
        with patch("ml.news_parser.model_from_environment", return_value=model), patch("ml.news_parser.time.time") as clock:
            clock.return_value = 1000
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport(errors=1, retry_at=1120))
            self.assertEqual(len(output.read_text().splitlines()), 1)
            self.assertEqual([RawNews.model_validate_json(line).status for line in source.read_text().splitlines()],
                             ["parsed", "new", "new"])
            clock.return_value = 1119
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport(retry_at=1120))
            self.assertEqual(model.complete_json.call_count, 2)
            clock.return_value = 1120
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport())
        self.assertEqual(model.complete_json.call_count, 4)
        results = [NewsResult.model_validate_json(line) for line in output.read_text().splitlines()]
        self.assertEqual([result.document_id for result in results], ["0", "1", "2"])
        self.assertEqual(json.loads(output.with_name(output.name + ".retry.json").read_text())["articles"], {})

    def test_gateway_transport_failures_back_off_without_charging_articles(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        articles = [DOCUMENT.model_copy(update={"document_id": str(i)}) for i in range(2)]
        source.write_text("".join(article.model_dump_json() + "\n" for article in articles), encoding="utf-8")
        model = Mock()
        model.complete_json.side_effect = [GatewayUnavailable("сбой транспорта"), GatewayError(503, "недоступно"),
                                           '{"events":[]}', '{"events":[]}']
        with patch("ml.news_parser.model_from_environment", return_value=model), patch("ml.news_parser.time.time") as clock:
            clock.return_value = 1000
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport(errors=1, retry_at=1005))
            clock.return_value = 1005
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport(errors=1, retry_at=1015))
            self.assertEqual(json.loads(output.with_name(output.name + ".retry.json").read_text())["articles"], {})
            self.assertEqual(output.read_text(), "")
            clock.return_value = 1015
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport())
        self.assertEqual(model.complete_json.call_count, 4)
        self.assertEqual(len(output.read_text().splitlines()), 2)

    def test_auth_failure_does_not_schedule_a_busy_loop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, output = root / "news.jsonl", root / "news-events.jsonl"
        source.write_text(DOCUMENT.model_dump_json() + "\n", encoding="utf-8")
        model = Mock()
        model.complete_json.side_effect = GatewayError(401, "нет доступа")
        with patch("ml.news_parser.model_from_environment", return_value=model):
            self.assertEqual(run_news_batch(source, output, limit=3), BatchReport(errors=1))
        self.assertEqual(model.complete_json.call_count, 1)
        self.assertEqual(output.read_text(), "")
        self.assertFalse(output.with_name(output.name + ".retry.json").exists())

    def test_standalone_drains_ready_batches_and_sleeps_until_gateway_retry(self):
        reports = [BatchReport(has_ready=True), BatchReport(retry_at=1012), KeyboardInterrupt]
        with (patch("ml.news_parser.run_news_batch", side_effect=reports) as batch,
              patch("ml.news_parser.time.time", return_value=1000), patch("ml.news_parser.time.sleep") as sleep):
            self.assertEqual(main(["--interval", "300", "--limit", "3"]), 0)
        self.assertEqual(batch.call_count, 3)
        sleep.assert_called_once_with(12)

    def test_gateway_parses_retry_after_seconds_and_http_dates(self):
        adapter = ChatCompletionsAdapter("https://example.test/v1", "test-key", "test-model")
        now = datetime.fromtimestamp(1000, tz=timezone.utc)
        header_date = format_datetime(datetime.fromtimestamp(1042, tz=timezone.utc), usegmt=True)
        for value, seconds in [("120", 120), (header_date, 42), ("negative", None)]:
            error = HTTPError("https://example.test/v1", 429, "slow", {"retry-after": value}, io.BytesIO())
            with (self.subTest(value=value), patch("ml.llm_adapter.urlopen", side_effect=error),
                  patch("ml.llm_adapter.datetime") as clock, self.assertRaises(GatewayError) as raised):
                clock.now.return_value = now
                adapter.complete_json("Инструкции", "Текст")
            self.assertEqual(raised.exception.retry_after, seconds)

    def test_gateway_check_uses_a_short_prompt_without_opening_article_files(self):
        model = Mock(model="test-model")
        model.complete_json.return_value = '{"ok": true}'
        with patch("ml.news_parser.model_from_environment", return_value=model):
            with tempfile.TemporaryDirectory() as directory:
                missing = f"{directory}/missing-source.jsonl"
                self.assertEqual(main(["--check-gateway", "--input", missing]), 0)
        model.complete_json.assert_called_once_with("Ответь только JSON-объектом.", 'Верни {"ok": true}.')

    def parse(self, payload):
        model = Mock()
        model.complete_json.return_value = json.dumps(payload, ensure_ascii=False)
        return parse_news(DOCUMENT, adapter=model)

    def test_extracts_multiple_events_without_merging_plan_with_financing(self):
        funded = planned(event_type="funding_received", stage="completed", company_role="beneficiary",
                         description="Получен заём", evidence=FUNDED)
        result = self.parse({"events": [planned(), funded, funded]})
        self.assertEqual(result.status, "extracted")
        self.assertEqual([(event.event_type, event.stage) for event in result.events],
                         [("production_launch", "planned"), ("funding_received", "completed")])
        self.assertIsNone(result.events[0].inn)

    def test_reports_partial_result_and_rejects_invented_evidence(self):
        result = self.parse({"events": [planned(evidence="Компания уже открыла цех."), planned()]})
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.events), 1)
        self.assertIn("цитата отсутствует", result.diagnostics[0])

    def test_all_invalid_is_retryable_and_not_no_events(self):
        for row in (planned(evidence=TITLE), planned(inn="7700000009"), planned(event_type="invented")):
            with self.subTest(row=row), self.assertRaises(ClassificationError):
                self.parse({"events": [row]})
        self.assertEqual(self.parse({"events": []}).status, "no_events")

    def test_rejects_wrong_response_shape(self):
        with self.assertRaisesRegex(ClassificationError, "массивом events"):
            self.parse({"events": {}, "comment": "x"})

    def test_inn_belongs_to_the_company_not_its_contractor(self):
        for owner, valid in (("Механика", True), ("Подрядчик", False)):
            quote = (f"ООО «{owner}» (ИНН 7800000002) финансирует проект. "
                     "ООО «Механика» планирует открыть новый цех.")
            doc = DOCUMENT.model_copy(update={"text": TITLE + "\n\n" + quote})
            model = Mock()
            model.complete_json.return_value = json.dumps({"events": [planned(evidence=quote, inn="7800000002")]})
            with self.subTest(owner=owner):
                if valid:
                    self.assertEqual(parse_news(doc, adapter=model).events[0].inn, "7800000002")
                else:
                    with self.assertRaisesRegex(ClassificationError, "не связывает ИНН"):
                        parse_news(doc, adapter=model)

    def test_completed_launch_cannot_be_proven_only_by_a_plan(self):
        with self.assertRaisesRegex(ClassificationError, "будущий запуск"):
            self.parse({"events": [planned(stage="completed")]})

    def test_retries_failed_article_and_skips_successful_one(self):
        model = Mock()
        model.complete_json.side_effect = [
            ClassificationError("временная ошибка модели"),
            json.dumps({"events": [planned()]}, ensure_ascii=False),
        ]
        line = DOCUMENT.model_dump_json() + "\n"
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
            completed = set()
            self.assertEqual(process_available(io.StringIO(line), output, completed, model), 1)
            self.assertEqual(completed, set())
            self.assertEqual(process_available(io.StringIO(line), output, completed, model), 0)
            self.assertEqual(process_available(io.StringIO(line), output, completed, model), 0)
            output.seek(0)
            result, = [NewsResult.model_validate_json(line) for line in output]
            self.assertEqual(result.status, "extracted")
        self.assertEqual(model.complete_json.call_count, 2)

    def test_v4_skips_irrelevant_article_without_using_model(self):
        item = DOCUMENT.model_copy(update={"text": "Матч\n\nКоманды сыграли в футбол."})
        model = Mock()
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
            self.assertEqual(process_available(io.StringIO(item.model_dump_json() + "\n"), output, set(), model), 0)
            output.seek(0)
            self.assertEqual(NewsResult.model_validate_json(output.readline()).status, "filtered_out")
        model.complete_json.assert_not_called()

    def test_v4_exports_raw_selection_and_a_report_without_model(self):
        sports = DOCUMENT.model_copy(update={"document_id": "sports", "text": "Матч\n\nКоманды сыграли в футбол."})
        source = io.StringIO(DOCUMENT.model_dump_json() + "\n" + sports.model_dump_json() + "\n")
        selected, report = io.StringIO(), io.StringIO()
        self.assertEqual(export_selection(source, selected, report, 2), (2, 1))
        self.assertEqual(RawDocument.model_validate_json(selected.getvalue()), DOCUMENT)
        self.assertEqual([json.loads(line)["send_to_llm"] for line in report.getvalue().splitlines()], [True, False])


def test_corrupt_rows_in_source_and_output_do_not_stop_news_batch(tmp_path, monkeypatch):
    source, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    source.write_bytes(b"\xff\n" + DOCUMENT.model_dump_json().encode() + b"\n")
    output.write_bytes(b"{invalid partial row")
    model = Mock()
    model.complete_json.return_value = '{"events":[]}'
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)

    run_news_batch(source, output, limit=1, min_score=None)

    assert source.read_bytes().splitlines()[0] == b"\xff"
    assert json.loads(source.read_bytes().splitlines()[1])["status"] == "parsed"
    assert output.read_bytes().splitlines()[0] == b"{invalid partial row"
    assert NewsResult.model_validate_json(output.read_bytes().splitlines()[1]).document_id == DOCUMENT.document_id


def test_scheduled_news_reuses_exact_result_across_sources_and_restart(tmp_path, monkeypatch):
    source, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    original = DOCUMENT
    copy = original.model_copy(update={"document_id": "copy", "source": type(original.source).model_validate(
        {"name": original.source.name, "url": "https://example.test/other"}
    )})
    model = Mock()
    model.complete_json.return_value = json.dumps({"events": [planned()]})
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)
    monkeypatch.setenv("NEWS_MODEL_REVISION", "reviewed-v1")
    source.write_text(original.model_dump_json() + "\n", encoding="utf-8")
    initial_bytes = source.read_bytes()
    options = dict(limit=1, min_score=None, update_status=False, reuse_equivalent=True)
    run_news_batch(source, output, **options)
    assert source.read_bytes() == initial_bytes
    with source.open("a", encoding="utf-8") as file:
        file.write(copy.model_dump_json() + "\n")
    run_news_batch(source, output, **options)

    first, second = [NewsResult.model_validate_json(line) for line in output.read_bytes().splitlines()]
    assert second.document_id == "copy"
    assert str(second.source.url) == "https://example.test/other"
    assert second.events == first.events
    assert model.complete_json.call_count == 1

    monkeypatch.setenv("NEWS_MODEL_REVISION", "reviewed-v2")
    with source.open("a", encoding="utf-8") as file:
        file.write(original.model_copy(update={"document_id": "new-version"}).model_dump_json() + "\n")
    run_news_batch(source, output, **options)
    assert model.complete_json.call_count == 2


def test_gateway_reports_only_valid_usage_without_request_data(monkeypatch, caplog):
    import logging

    response = {
        "choices": [{"message": {"content": '{"events":[]}'}}],
        "usage": {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168,
                  "input": "private text", "prompt_cache_miss_tokens": True},
    }
    monkeypatch.setattr("ml.llm_adapter.urlopen", lambda *_, **__: io.BytesIO(json.dumps(response).encode()))
    model = ChatCompletionsAdapter("https://example.test", "private-key", "pinned-model")
    with caplog.at_level(logging.INFO, logger="ml.llm_adapter"):
        model.complete_json("private prompt", "private document")
    usage = json.loads(caplog.records[-1].getMessage())
    assert usage["usage"] == {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168}
    assert "private" not in repr(usage)


def test_scheduled_index_reads_new_articles_and_rebuilds_after_replacement(tmp_path, monkeypatch):
    from ml.news_index import NewsArchiveIndex

    raw, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    original = DOCUMENT.model_copy(update={"document_id": "original"})
    added = DOCUMENT.model_copy(update={"document_id": "appended", "text": DOCUMENT.text + "\nДополнение."})
    final = DOCUMENT.model_copy(update={"document_id": "replacement", "text": DOCUMENT.text + "\nСведения."})
    indexed = []
    remember = NewsArchiveIndex._record_article

    def observe(self, row, offset):
        indexed.append(row.document_id)
        return remember(self, row, offset)

    monkeypatch.setattr(NewsArchiveIndex, "_record_article", observe)
    model = Mock()
    model.complete_json.return_value = json.dumps({"events": [planned()]})
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)
    options = dict(limit=5, min_score=None, update_status=False, reuse_equivalent=True)
    raw.write_text(original.model_dump_json() + "\n")
    run_news_batch(raw, output, **options)
    run_news_batch(raw, output, **options)
    assert indexed == ["original"]
    with raw.open("a") as file:
        file.write(added.model_dump_json() + "\n")
    run_news_batch(raw, output, **options)
    assert indexed == ["original", "appended"]
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_text(final.model_dump_json() + "\n")
    replacement.replace(raw)
    run_news_batch(raw, output, **options)
    assert indexed == ["original", "appended", "replacement"]
    assert model.complete_json.call_count == 3


def test_scheduled_index_rechecks_changed_text_at_same_source_id(tmp_path, monkeypatch):
    raw, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw.write_text(DOCUMENT.model_dump_json() + "\n")
    model = Mock()
    model.complete_json.return_value = json.dumps({"events": [planned()]})
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)
    options = dict(limit=5, min_score=None, update_status=False, reuse_equivalent=True)
    run_news_batch(raw, output, **options)
    corrected = DOCUMENT.model_copy(update={"text": DOCUMENT.text + "\nУточнение источника."})
    with raw.open("a") as file:
        file.write(corrected.model_dump_json() + "\n")
    run_news_batch(raw, output, **options)
    assert model.complete_json.call_count == 2


def test_scheduled_index_relinks_identical_text_when_source_name_is_corrected(tmp_path, monkeypatch):
    raw, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw.write_text(DOCUMENT.model_dump_json() + "\n")
    model = Mock()
    model.complete_json.return_value = json.dumps({"events": [planned()]})
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)
    options = dict(limit=5, min_score=None, update_status=False, reuse_equivalent=True)
    run_news_batch(raw, output, **options)
    corrected = DOCUMENT.model_copy(update={"source": DOCUMENT.source.model_copy(update={"name": "Уточнённый источник"})})
    with raw.open("a") as file:
        file.write(corrected.model_dump_json() + "\n")
    run_news_batch(raw, output, **options)
    run_news_batch(raw, output, **options)
    results = [NewsResult.model_validate_json(line) for line in output.read_bytes().splitlines()]
    assert len(results) == 2
    assert results[-1].source == corrected.source
    assert model.complete_json.call_count == 1


def test_scheduled_index_binds_legacy_result_before_raw_archive_replacement(tmp_path, monkeypatch):
    raw, output = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw.write_text(DOCUMENT.model_dump_json() + "\n")
    model = Mock()
    model.complete_json.return_value = json.dumps({"events": [planned()]})
    monkeypatch.setattr("ml.news_parser.model_from_environment", lambda **_: model)
    run_news_batch(raw, output, limit=1, min_score=None)
    options = dict(limit=5, min_score=None, update_status=False, reuse_equivalent=True)
    run_news_batch(raw, output, **options)
    assert model.complete_json.call_count == 1
    replacement = tmp_path / "replacement.jsonl"
    corrected = DOCUMENT.model_copy(update={"text": DOCUMENT.text + "\nПодтверждённое уточнение."})
    replacement.write_text(corrected.model_dump_json() + "\n")
    replacement.replace(raw)
    run_news_batch(raw, output, **options)
    assert model.complete_json.call_count == 2
