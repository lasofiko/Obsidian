import json
import os
import sys

import pytest

from ml.evaluate import main
from ml.test_extractor import COMPANY, INN, PURCHASE, RAD_TEXT
from shared.contracts import Company, RawRecord

SOURCE = "РАД"
DATE = "2026-12-04"
KEY = f"eis:{PURCHASE}:4"


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    final = RawRecord(
        source=SOURCE, source_url="https://tender.lot-online.ru/example/final", source_record_id="winner",
        text=RAD_TEXT.replace("по лоту: ", ""), published_at=f"{DATE}T09:00:00+03:00",
        metadata={"protocol": {
            "kind": "final", "representation": "docx", "purchase_number": PURCHASE,
            "protocol_number": "TEST-01", "revision": "1",
            "participants": [{"role": "winner", "inn": INN, "name": COMPANY, "lot_number": "4"}],
        }},
    )
    cancellation_text = f"Комиссия решила отменить итоговый протокол № TEST-01 закупки № {PURCHASE} по лоту №4."
    cancellation = RawRecord(
        source=SOURCE, source_url="https://tender.lot-online.ru/example/cancellation", source_record_id="cancellation",
        text=cancellation_text, published_at="2026-12-05T09:00:00+03:00",
        metadata={"protocol": {
            "kind": "cancellation", "representation": "pdf", "purchase_number": PURCHASE,
            "protocol_number": "TEST-02", "lot_numbers": ["4"],
        }},
    )
    stale = final.model_copy(update={"source_record_id": "stale-final"})
    requires_model = RawRecord(
        source="Другой источник", source_url="https://example.test/other", source_record_id="other",
        text="Протокол в формате для классификатора",
    )
    corpus_path = tmp_path / "records.jsonl"
    corpus_path.write_text("\n".join(record.model_dump_json() for record in
                                    (final, cancellation, stale, requires_model)), encoding="utf-8")
    registry_path = tmp_path / "companies.jsonl"
    registry_path.write_text(Company(inn=INN, name=COMPANY, as_of=DATE).model_dump_json(), encoding="utf-8")
    labels_path = tmp_path / "labels.json"
    monkeypatch.setattr(sys, "argv", ["ml.evaluate", "--records", str(corpus_path), "--registry", str(registry_path),
                                    "--labels", str(labels_path), "--local-only"])
    winner = {
        "status": "verified", "event_type": "construction_tender_won", "event_date": DATE,
        "event_key": KEY, "revision": 1, "inn": INN, "company_name": COMPANY, "outcome": "published",
        "evidence": "По результатам ранжировки заявок признать Победителем запроса цен:",
    }
    active = [{"event_key": KEY, "inn": INN, "rule_ids": ["tender_winner_credit"],
               "source_urls": [str(final.source_url)]}]
    lifecycle = {"case_id": "synthetic-lifecycle", "steps": [
        {"source": SOURCE, "source_record_id": "winner", "candidate": winner, "active_events": active,
         "notifications": [{"event_key": KEY, "revision": 1, "kind": "published"}]},
        {"source": SOURCE, "source_record_id": "winner", "active_events": active, "notifications": []},
        {"source": SOURCE, "source_record_id": "cancellation",
         "candidate": {"status": "cancelled", "event_key": KEY, "revision": 2, "outcome": "cancelled",
                       "evidence": cancellation_text},
         "active_events": [], "notifications": [{"event_key": KEY, "revision": 2, "kind": "cancelled"}]},
        {"source": SOURCE, "source_record_id": "stale-final", "candidate": dict(winner, outcome="stale"),
         "active_events": [], "notifications": []},
    ]}
    return labels_path, {"registry_as_of": DATE, "cases": [lifecycle]}, requires_model


def _write_labels(path, labels):
    path.write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")


def _read_output(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("bad_field", ["registry_as_of", "evidence", "labelled_repeat"])
def test_replay_validates_labels_before_connecting(corpus, capsys, bad_field):
    path, labels, _ = corpus
    lifecycle = labels["cases"][0]["steps"]
    if bad_field == "registry_as_of":
        labels["registry_as_of"] = "2026-11-30"
    elif bad_field == "evidence":
        lifecycle[0]["candidate"]["evidence"] = "недословная цитата"
    else:
        lifecycle[1]["candidate"] = lifecycle[0]["candidate"]
    _write_labels(path, labels)
    assert main() == 2
    summary, = _read_output(capsys)
    assert summary["component"] == "replay_setup"


@pytest.mark.skipif(os.getenv("FACTSCOPE_TEST_DB") != "1", reason="Требуется отдельная БД factscope_test")
@pytest.mark.parametrize("select_case", [False, True])
def test_replay_worker_preserves_lot_and_publication_lifecycle(corpus, capsys, monkeypatch, select_case):
    path, labels, _ = corpus
    _write_labels(path, labels)
    if select_case:
        monkeypatch.setattr(sys, "argv", [*sys.argv, "--case", "synthetic-lifecycle"])
    assert main() == (0 if select_case else 2)
    *steps, summary = _read_output(capsys)
    assert [step["outcome"] for step in steps] == ["published", "published", "cancelled", "stale"]
    assert all(not step["mismatches"] for step in steps)
    assert summary["model_mode"] == "local_only"
    assert summary["status"] == ("completed" if select_case else "incomplete")
    assert summary["coverage"] == {"corpus_records": 4, "labelled_records": 3, "unlabelled_records": 1,
                                   "steps": 4, "completed": 4,
                                   "dependency_errors": 0, "blocked_steps": 0}
    assert summary["classification"] == {
        "scored": 3, "correct_status": 3, "correct_decision": 3, "inn_checks": 2, "correct_inn": 2,
    }
    assert summary["evidence"] == {"scored": 3, "correct": 3}
    assert summary["publications"] == {"matched": 1, "unexpected": 0, "missing": 0}


@pytest.mark.skipif(os.getenv("FACTSCOPE_TEST_DB") != "1", reason="Требуется отдельная БД factscope_test")
def test_replay_reports_coverage_and_leaves_independent_case_scorable(corpus, capsys):
    path, labels, other = corpus
    blocked = {"source": other.source, "source_record_id": other.source_record_id,
               "candidate": {"status": "unverified", "outcome": "unverified", "reason_contains": "вне сценария"},
               "active_events": [], "notifications": []}
    repeat = {key: value for key, value in blocked.items() if key != "candidate"}
    labels["cases"].insert(0, {"case_id": "requires-model", "steps": [blocked, repeat]})
    _write_labels(path, labels)
    assert main() == 2
    failed, skipped, *steps, summary = _read_output(capsys)
    assert failed["status"] == "incomplete"
    assert skipped["status"] == "blocked_by_previous_step"
    assert len(steps) == 4 and summary["classification"]["scored"] == 3
    assert summary["coverage"]["dependency_errors"] == summary["coverage"]["blocked_steps"] == 1


@pytest.mark.skipif(os.getenv("FACTSCOPE_TEST_DB") != "1", reason="Требуется отдельная БД factscope_test")
def test_replay_counts_wrong_publication_separately_from_candidate(corpus, capsys, monkeypatch):
    path, labels, _ = corpus
    labels["cases"][0]["steps"][0]["active_events"][0]["inn"] = "7800000002"
    _write_labels(path, labels)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--case", "synthetic-lifecycle"])
    assert main() == 1
    first, *_, summary = _read_output(capsys)
    assert first["mismatches"] == ["active_events"]
    assert summary["coverage"]["completed"] == 4
    assert summary["classification"]["correct_decision"] == 3
    assert summary["publications"] == {"matched": 0, "unexpected": 1, "missing": 1}
