"""Reviewed public excerpts with explicit expected outcomes at the verification boundary."""
from datetime import date
import json
from pathlib import Path

import pytest

from backend.signal_inputs import extract_signal
from shared.contracts import RawRecord

CASES = json.loads((Path(__file__).parent / "fixtures/news-source-controls.json").read_text(encoding="utf-8"))


class NoRegistryLookup:
    def by_inn(self, inn):
        pytest.fail("A rejected claim reached the registry")

    def by_name(self, name):
        pytest.fail("A rejected claim reached the registry")


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_reference_news_holds_unproven_commercial_claims(case):
    event = {**case["event"], "evidence": case["quote"], "description": case["quote"]}
    raw = RawRecord(source=case["source"], source_url=case["url"], source_record_id=case["id"], text=case["quote"],
                    metadata={"document_type": "news_event", "news_event": event})
    candidate = extract_signal(raw, registry=NoRegistryLookup(), today=date(2026, 12, 7))
    assert candidate.status == "unverified"
    assert case["reason"] in candidate.reason
