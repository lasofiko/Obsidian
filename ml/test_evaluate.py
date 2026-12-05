import json
import sys

import pytest

from backend.models.contracts import Candidate
from ml import evaluate, extractor
from ml.classifier import ClassificationError, TenderFacts
from ml.test_extractor import document, facts


@pytest.mark.parametrize("failure", ["classifier", "registry", None])
def test_evaluation_distinguishes_unverified_from_dependency_failure(tmp_path, monkeypatch, capsys, failure):
    fixture = tmp_path / "cases.json"
    fixture.write_text(json.dumps([{"case_id": "control", "raw_document": document().model_dump(mode="json"),
                                    "expected": {"status": "unverified"}}]), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["ml.evaluate", "--fixtures", str(fixture)])
    monkeypatch.setenv("MSP_DB_PATH", str(tmp_path / "missing.sqlite3"))

    def classify(_):
        if failure == "classifier":
            raise ClassificationError("Модель недоступна")
        return facts() if failure == "registry" else TenderFacts(outcome="irrelevant")

    monkeypatch.setattr(extractor, "classify_protocol", classify)
    exit_code = evaluate.main()
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    if failure:
        assert exit_code == 2 and summary["status"] == "incomplete"
        assert summary["component"] == failure and summary["completed"] == 0
        assert "status_accuracy" not in summary
    else:
        assert exit_code == 0 and summary["status_accuracy"] == 1


@pytest.mark.parametrize("status,changes,mismatches", [
    ("verified", {}, []),
    ("verified", {"event_key": "eis:32400000001:2", "event_date": "2026-01-03"}, ["event_date", "event_key"]),
    ("cancelled", {"event_key": "eis:32400000001:2", "revision": 1}, ["event_key", "revision"]),
    ("cancelled", {"evidence": "Строка без доказательства"}, ["evidence"]),
])
def test_evaluation_checks_decision_fields_not_only_status(tmp_path, monkeypatch, capsys, status, changes, mismatches):
    quote = "Подтверждающая цитата"
    doc = document(quote + "\nСтрока без доказательства")
    expected = {"status": status, "event_key": "eis:32400000001:1", "min_revision": 2, "evidence": quote}
    if status == "verified":
        expected.update(event_type="construction_tender_won", inn="7700000009", company_name="ООО Тестмонтаж")
    case = {"case_id": "control", "raw_document": doc.model_dump(mode="json"),
            "expected": expected, "event_date": "2026-01-01"}
    fixture = tmp_path / "cases.json"
    fixture.write_text(json.dumps([case]), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["ml.evaluate", "--fixtures", str(fixture)])
    candidate = Candidate.model_validate(expected | {"reason": "Решение", "description": "Описание",
                                                     "event_date": case["event_date"], "revision": 2} | changes)
    monkeypatch.setattr(evaluate, "extract_candidate", lambda *_args, **_kwargs: candidate)

    assert evaluate.main() == int(bool(mismatches))
    verdict, summary = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert verdict["mismatches"] == mismatches
    assert verdict["exact_evidence"]
    assert summary["matched_cases"] == int(not mismatches)
