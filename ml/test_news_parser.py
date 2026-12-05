import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.models.contracts import RawDocument
from collectors.news_storage import RawNews
from ml.llm_adapter import ClassificationError
from ml.news_filter import export_selection
from ml.news_parser import NewsResult, main, parse_news, process_available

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
        with patch("ml.news_parser.model_from_environment", return_value=model):
            self.assertEqual(main(args), 1)
            self.assertEqual([json.loads(line)["status"] for line in source.read_text().splitlines()], ["new", "parsed"])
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
