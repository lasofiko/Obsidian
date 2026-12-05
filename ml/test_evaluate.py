import json
import sys

import pytest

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
