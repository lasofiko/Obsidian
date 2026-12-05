"""Проверка ML на размеченных протоколах с выводом кандидатов и метрик."""

import argparse
import json
from pathlib import Path

from backend.models.contracts import RawDocument
from ml.classifier import ClassificationError
from ml.deduplicator import tender_event_key
from ml.entity_resolver import company_name_key
from ml.extractor import extract_candidate

DEFAULT_FIXTURES = Path(__file__).resolve().parents[1] / "data/evaluation/development.json"


def _local_only(_text: str):
    raise ClassificationError("Для этого формата нужен внешний классификатор")


def _mismatches(case, candidate, exact_evidence):
    expected = case["expected"]
    if candidate.status != expected["status"]:
        return ["status"]
    if candidate.status == "unverified":
        return []

    mismatches = []
    if candidate.status == "verified":
        if candidate.event_type != expected.get("event_type"):
            mismatches.append("event_type")
        if candidate.inn != expected.get("inn"):
            mismatches.append("inn")
        if company_name_key(candidate.company_name) != company_name_key(expected.get("company_name") or ""):
            mismatches.append("company_name")
        if case.get("event_date") and str(candidate.event_date) != case["event_date"]:
            mismatches.append("event_date")
    if key := expected.get("event_key"):
        if candidate.event_key != key:
            mismatches.append("event_key")
    elif number := case.get("procurement_number"):
        if not candidate.event_key.startswith(tender_event_key(number, "")):
            mismatches.append("event_key")
    if candidate.revision < expected.get("min_revision", 1):
        mismatches.append("revision")
    expected_quote = " ".join((expected.get("evidence") or "").split())
    if not exact_evidence or expected_quote not in " ".join(candidate.evidence.split()):
        mismatches.append("evidence")
    return mismatches


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--fixtures", type=Path, help="Короткие выдержки development/holdout")
    inputs.add_argument("--records", type=Path, help="Полные документы RawRecord JSONL для прогона worker")
    parser.add_argument("--case", help="Проверить один случай по case_id")
    parser.add_argument("--local-only", action="store_true", help="Проверять локальным парсером без обращения к LLM")
    parser.add_argument("--pdf", type=Path, help="Полный локальный PDF исходного документа для --case")
    parser.add_argument("--labels", type=Path, help="Разметка сценариев для --records")
    parser.add_argument("--registry", type=Path, help="Зафиксированный экспорт Company JSONL для --records")
    arguments = parser.parse_args()
    if arguments.records:
        if not arguments.labels or not arguments.registry or arguments.pdf:
            parser.error("--records требует --labels и --registry и несовместим с --pdf")
        from ml.evaluate_replay import evaluate_replay

        return evaluate_replay(arguments.records, arguments.labels, arguments.registry,
                               case_id=arguments.case, local_only=arguments.local_only)
    if arguments.labels or arguments.registry:
        parser.error("--labels и --registry требуют --records")
    if arguments.pdf and not arguments.case:
        parser.error("--pdf требует --case")

    fixtures = json.loads((arguments.fixtures or DEFAULT_FIXTURES).read_text(encoding="utf-8"))
    cases = [case for case in fixtures if not arguments.case or case["case_id"] == arguments.case]
    if not cases:
        parser.error("В файле нет указанного случая")

    status_correct = signal_tp = signal_fp = signal_fn = evidence_correct = matched_cases = 0
    for completed, case in enumerate(cases):
        raw = dict(case["raw_document"])
        if arguments.pdf:
            from collectors.tenders import _pdf_text

            raw["text"] = _pdf_text(arguments.pdf.read_bytes(), raw["source"]["url"])
        document = RawDocument.model_validate(raw)
        try:
            candidate = extract_candidate(document, classify=_local_only if arguments.local_only else None,
                                          raise_on_dependency_error=True)
        except (ClassificationError, OSError) as exc:
            print(json.dumps({
                "status": "incomplete", "cases": len(cases), "completed": completed,
                "case_id": case["case_id"],
                "component": "classifier" if isinstance(exc, ClassificationError) else "registry",
                "error_type": type(exc).__name__,
            }, ensure_ascii=False))
            return 2
        expected = case["expected"]
        expected_signal = expected["status"] == "verified"
        actual_signal = candidate.status == "verified"
        exact_evidence = bool(candidate.evidence and candidate.evidence in document.text)
        mismatches = _mismatches(case, candidate, exact_evidence)
        correct_signal = expected_signal and actual_signal and not mismatches
        status_correct += candidate.status == expected["status"]
        signal_tp += correct_signal
        signal_fp += actual_signal and not correct_signal
        signal_fn += expected_signal and not correct_signal
        evidence_correct += exact_evidence
        matched_cases += not mismatches
        print(json.dumps({
            "case_id": case["case_id"], "source": str(document.source.url),
            "role": "winner" if actual_signal else None,
            "candidate": candidate.model_dump(mode="json"),
            "expected_status": expected["status"], "exact_evidence": exact_evidence, "mismatches": mismatches,
        }, ensure_ascii=False))

    print(json.dumps({
        "cases": len(cases), "matched_cases": matched_cases, "status_accuracy": status_correct / len(cases),
        "signal_precision": signal_tp / (signal_tp + signal_fp) if signal_tp + signal_fp else None,
        "signal_recall": signal_tp / (signal_tp + signal_fn) if signal_tp + signal_fn else None,
        "exact_evidence_count": evidence_correct,
    }, ensure_ascii=False))
    return int(matched_cases != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
