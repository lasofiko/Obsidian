import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from ml.pipeline import main


class PipelineTest(unittest.TestCase):
    def test_follow_drains_batches_between_source_polls_and_observes_gateway_deadline(self):
        clock = self.enterContext(patch("ml.pipeline.time"))
        seconds = [0]
        clock.monotonic.side_effect = lambda: seconds[0]
        clock.time.side_effect = lambda: 1000 + seconds[0]

        def advance(duration):
            seconds[0] += duration

        clock.sleep.side_effect = advance
        polls, batches = [], []
        self.enterContext(patch("ml.pipeline.news.main", side_effect=lambda _: polls.append(seconds[0])))
        self.enterContext(patch("ml.pipeline.vacancies.main", return_value=0))
        reports = iter([SimpleNamespace(has_ready=True, retry_at=None),
                        SimpleNamespace(has_ready=False, retry_at=1120),
                        SimpleNamespace(has_ready=False, retry_at=None)])

        def batch(_source, _output, *, limit):
            self.assertEqual(limit, 3)
            batches.append(seconds[0])
            result = next(reports, None)
            if result is None:
                raise KeyboardInterrupt
            return result

        self.enterContext(patch("ml.pipeline.news_parser.run_news_batch", side_effect=batch))
        self.assertEqual(main(["--interval", "300", "--limit", "3"]), 0)
        self.assertEqual(batches, [0, 0, 120, 300])
        self.assertEqual(polls, [0, 300])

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
