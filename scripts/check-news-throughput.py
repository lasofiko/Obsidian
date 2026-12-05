"""Replay the old and current news schedulers without network access or real sleeps."""

import argparse
import io
import json
import logging
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, contextmanager
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ml
from collectors.news_storage import RawNews
from ml.news_filter import score_news

BASELINE = "122c64a2f28ec38f3cdf1beb578de683d2070d38"
ARTICLE_COUNT = 260
BAD_QUOTES = {1, 2}
RATE_LIMITED = 10
SOURCE_INTERVAL = 300
BATCH_LIMIT = 3
RETRY_AFTER = 120
SERVICE_TIME = 1
EPOCH = 1_800_000_000
BASE_URL = "https://example.invalid/v1"


def article(number):
    name = f"Маяк-{number:03}"
    title = f"Промышленное предприятие {name} расширило производство"
    quote = f"ООО «{name}» запустило новую производственную линию комплектующих."
    return name, title, quote


class Clock:
    def __init__(self):
        self.seconds = 0.0
        self.waits = []
        self.should_stop = lambda: False

    def time(self):
        return EPOCH + self.seconds

    def monotonic(self):
        return self.seconds

    def sleep(self, delay):
        if self.should_stop():
            raise KeyboardInterrupt
        if len(self.waits) >= 1000:
            raise RuntimeError("The pipeline failed to drain the benchmark queue")
        self.waits.append(delay)
        self.seconds += delay


class Gateway:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.successes = []
        self.rate_limit_at = None

    def open(self, request, **_):
        if request.full_url != BASE_URL + "/chat/completions":
            raise RuntimeError("A benchmark request attempted to leave the mock gateway")
        if len(self.calls) >= 3500:
            raise RuntimeError("The pipeline exceeded the benchmark request budget")
        text = json.loads(request.data)["messages"][1]["content"]
        number = int(text.split("Маяк-", 1)[1][:3])
        started = self.clock.seconds
        self.clock.seconds += SERVICE_TIME
        if number == RATE_LIMITED and self.rate_limit_at is None:
            self.rate_limit_at = self.clock.seconds
            self.calls.append((number, started, 429))
            headers = Message()
            headers["Retry-After"] = str(RETRY_AFTER)
            body = io.BytesIO(b'{"error":{"message":"mock rate limit"}}')
            raise HTTPError(request.full_url, 429, "Too Many Requests", headers, body)

        self.calls.append((number, started, 200))
        name, _, quote = article(number)
        if number in BAD_QUOTES:
            quote = "Фрагмент отсутствует в исходной статье."
        else:
            self.successes.append((number, self.clock.seconds))
        event = {
            "event_type": "production_launch", "stage": "completed", "scope": "company",
            "company_name": name, "company_role": "main_company",
            "description": "Состоялся запуск линии", "evidence": quote,
        }
        content = json.dumps({"events": [event]}, ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        return io.BytesIO(body)

    def complete(self):
        return (len({number for number, _ in self.successes}) == ARTICLE_COUNT - len(BAD_QUOTES)
                and all(sum(number == bad for number, _, _ in self.calls) >= 2 for bad in BAD_QUOTES))


def seed_queue(directory):
    with (directory / "news.jsonl").open("w", encoding="utf-8") as target:
        for number in range(1, ARTICLE_COUNT + 1):
            _, title, quote = article(number)
            if not score_news(title, quote)["send_to_llm"]:
                raise RuntimeError("The benchmark fixture contains an irrelevant article")
            document = RawNews(
                document_id=f"bench:{number:03}",
                source={"name": "Учебная статья", "url": f"https://example.invalid/news/{number}"},
                text=f"{title}\n\n{quote}",
            )
            target.write(document.model_dump_json() + "\n")


@contextmanager
def fresh_modules(ref):
    """Recreate parser, gateway adapter and scheduler just as they load at process start."""
    with ExitStack() as stack:
        modules = []
        for name in ("llm_adapter", "news_parser", "pipeline"):
            relative = f"ml/{name}.py"
            source = (subprocess.check_output(["git", "show", f"{ref}:{relative}"], cwd=ROOT, text=True)
                      if ref else (ROOT / relative).read_text(encoding="utf-8"))
            alias = f"ml.{name}"
            module = ModuleType(alias)
            module.__file__ = str(ROOT / relative)
            module.__package__ = "ml"
            stack.enter_context(patch.dict(sys.modules, {alias: module}))
            stack.enter_context(patch.object(ml, name, module, create=True))
            exec(compile(source, relative, "exec"), module.__dict__)
            modules.append(module)
        yield modules


def run(ref, directory):
    seed_queue(directory)
    clock = Clock()
    gateway = Gateway(clock)
    source_polls = []
    model_batch_sizes = []
    output = directory / "news-events.jsonl"

    def collect(_args):
        source_polls.append(clock.seconds)
        return 0

    def observe_batch(function):
        def observed(*args, **kwargs):
            before = len(gateway.calls)
            result = function(*args, **kwargs)
            model_batch_sizes.append(len(gateway.calls) - before)
            return result
        return observed

    args = ["--data-dir", str(directory), "--limit", str(BATCH_LIMIT), "--interval", str(SOURCE_INTERVAL)]
    for restarting in (False, True):
        clock.should_stop = gateway.complete if restarting else lambda: gateway.rate_limit_at is not None
        with fresh_modules(ref) as (adapter, parser, pipeline), ExitStack() as patches:
            model = adapter.ChatCompletionsAdapter(BASE_URL, "mock-test-key", "mock-model")
            patches.enter_context(patch.object(adapter, "urlopen", gateway.open))
            patches.enter_context(patch.object(adapter, "model_from_environment", return_value=model))
            patches.enter_context(patch.object(parser, "model_from_environment", return_value=model))
            patches.enter_context(patch.object(parser, "time", clock))
            patches.enter_context(patch.object(pipeline, "time", clock))
            patches.enter_context(patch.object(pipeline.news, "main", side_effect=collect))
            patches.enter_context(patch.object(pipeline.vacancies, "main", return_value=0))
            entrypoint = "main" if ref else "run_news_batch"
            patches.enter_context(patch.object(parser, entrypoint, observe_batch(getattr(parser, entrypoint))))
            if pipeline.main(args) != 0:
                raise RuntimeError("The scheduled pipeline failed to exit cleanly")
        if not restarting:
            if gateway.rate_limit_at is None:
                raise RuntimeError("The planned HTTP 429 was not reached")
            previously_completed = {number for number, _ in gateway.successes}
            before_restart = len(gateway.calls)
            restart_at = clock.seconds
            retry_path = output.with_name(output.name + ".retry.json")
            retry_saved_at_restart = retry_path.is_file()

    results = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    saved_results = Counter(row["document_id"] for row in results if row.get("events"))
    expected = {f"bench:{i:03}" for i in range(1, ARTICLE_COUNT + 1) if i not in BAD_QUOTES}
    calls = Counter(number for number, _, _ in gateway.calls)
    after_restart = gateway.calls[before_restart:]
    first_retry = next(t for number, t, _ in after_restart if number == RATE_LIMITED)
    wait_counts = Counter(clock.waits)
    state = json.loads(retry_path.read_text(encoding="utf-8")) if retry_path.is_file() else {}
    quarantined_count = sum(row["attempts"] >= 2 and row["retry_at"] is None
                            for row in state.get("articles", {}).values())
    return {
        "simulated_total_seconds": clock.seconds,
        "simulated_service_seconds": len(gateway.calls) * SERVICE_TIME,
        "simulated_wait_seconds": sum(clock.waits),
        "wait_count": len(clock.waits),
        "wait_seconds_distribution": {str(wait): count for wait, count in sorted(wait_counts.items())},
        "source_polls": len(source_polls),
        "nonempty_model_batches": sum(size > 0 for size in model_batch_sizes),
        "max_http_requests_per_batch": max(model_batch_sizes, default=0),
        "first_requests_in_order": [number for number, _, _ in gateway.calls[:12]],
        "http_calls": len(gateway.calls),
        "http_429": sum(status == 429 for _, _, status in gateway.calls),
        "first_request_seconds_after_429_post_restart": after_restart[0][1] - gateway.rate_limit_at,
        "target_retry_seconds_after_429_post_restart": first_retry - gateway.rate_limit_at,
        "requests_before_retry_after_post_restart": sum(t < gateway.rate_limit_at + RETRY_AFTER
                                                       for _, t, _ in after_restart),
        "restart_at_seconds": restart_at,
        "retry_state_saved_at_restart": retry_saved_at_restart,
        "completed_before_restart": len(previously_completed),
        "requests_for_completed_documents_after_restart": sum(i in previously_completed for i, _, _ in after_restart),
        "bad_quote_attempts": sum(calls[i] for i in BAD_QUOTES),
        "quarantined_articles": quarantined_count,
        "saved_event_rows": sum(saved_results.values()),
        "missing_valid_articles": len(expected - saved_results.keys()),
        "unexpected_event_rows": sum(count for key, count in saved_results.items() if key not in expected),
        "duplicate_event_rows": sum(count - 1 for count in saved_results.values()),
        "valid_model_results_at_seconds": {
            str(seconds): len({n for n, finished in gateway.successes if finished <= seconds})
            for seconds in (300, 600, 1800)
        },
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--baseline-ref", default=BASELINE, help="Git revision before the scheduler changes")
    cli.add_argument("--mode", choices=("both", "baseline", "current"), default="both")
    cli.add_argument("--output", type=Path, help="Also write the JSON summary to this file")
    args = cli.parse_args()
    logging.disable(logging.CRITICAL)
    report = {
        "fixture": {"relevant_articles": ARTICLE_COUNT, "permanent_bad_quotes": len(BAD_QUOTES),
                    "batch_limit": BATCH_LIMIT, "collection_interval_seconds": SOURCE_INTERVAL,
                    "mock_http_service_seconds": SERVICE_TIME, "retry_after_seconds": RETRY_AFTER,
                    "restart": "before the first wait after the simulated HTTP 429"},
        "baseline_ref": args.baseline_ref,
        "units": "Virtual serial time only. This run does not measure live source or gateway performance.",
    }
    with TemporaryDirectory(prefix="factscope-news-throughput-") as directory:
        for label, ref in (("baseline", args.baseline_ref), ("current", None)):
            if args.mode not in ("both", label):
                continue
            data = Path(directory) / label
            data.mkdir()
            report[label] = run(ref, data)
    formatted = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(formatted, encoding="utf-8")
    print(formatted, end="")
    current = report.get("current")
    if current and (
        current["missing_valid_articles"] or current["unexpected_event_rows"] or current["duplicate_event_rows"]
        or current["requests_for_completed_documents_after_restart"]
        or current["requests_before_retry_after_post_restart"]
        or current["max_http_requests_per_batch"] > BATCH_LIMIT
        or current["quarantined_articles"] != len(BAD_QUOTES)
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
