import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ml.pipeline import main


class PipelineTest(unittest.TestCase):
    def test_collection_only_keeps_job_and_filter_running_when_news_reports_an_error(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        collect = self.enterContext(patch("ml.pipeline.news.main", return_value=1))
        jobs = self.enterContext(patch("ml.pipeline.vacancies.main", return_value=0))
        filter_news = self.enterContext(patch("ml.pipeline.news_filter.main", return_value=0))
        model = self.enterContext(patch("ml.pipeline.news_parser.main"))

        self.assertEqual(main(["--data-dir", str(root), "--source", "rbc", "--collect-only"]), 1)

        collect.assert_called_once_with(["--output", str(root / "news.jsonl"), "--source", "rbc"])
        jobs.assert_called_once()
        self.assertIn(str(root / "vacancies.jsonl"), jobs.call_args.args[0])
        filter_news.assert_called_once()
        self.assertIn(str(root / "news-relevance.jsonl"), filter_news.call_args.args[0])
        model.assert_not_called()

    def test_sends_news_to_parser_and_requests_employer_snapshot(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("ml.pipeline.news.main", return_value=0))
        jobs = self.enterContext(patch("ml.pipeline.vacancies.main", return_value=0))
        model = self.enterContext(patch("ml.pipeline.news_parser.main", return_value=0))

        self.assertEqual(main(["--data-dir", str(root), "--limit", "3", "--vacancy-inn", "6163219921"]), 0)

        self.assertEqual(jobs.call_args.args[0][-3:], ["--inn", "6163219921", "--snapshot"])
        model.assert_called_once_with([
            "--input", str(root / "news.jsonl"), "--output", str(root / "news-events.jsonl"), "--limit", "3",
        ])
