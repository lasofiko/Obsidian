"""Контрольный адаптер DEV-01. Запускать в отдельном демонстрационном проекте Compose."""
import argparse
import json
from datetime import date
from pathlib import Path

from sqlalchemy import text

from backend.models.contracts import Candidate
from backend.processing import process_queue
from backend.repositories.registry import engine, import_companies
from backend.rules import PROCUREMENT_CONTRACT
from shared.contracts import Company, EventCandidate, Evidence, RawRecord

CASES = Path(__file__).resolve().parents[1] / "data/evaluation/development.json"
CONTRACT_EXAMPLES = (
    ("advance", False,
     "Подписан контракт. Аванс предусмотрен. Требуется обеспечение возврата аванса. "
     "Требуется банковское сопровождение.",
     "Аванс возвращён. Банковское сопровождение уже подключено."),
    ("warranty", True,
     "Финальная приёмка состоялась. Требуется отдельное обеспечение гарантийных обязательств.",
     "Обеспечение гарантийных обязательств предоставлено."),
    ("amendment", False,
     "Подписано дополнительное соглашение. Срок исполнения контракта продлён. "
     "Требуется продлить действующую гарантию исполнения. "
     "Размер обеспечения исполнения контракта увеличен. Сумма действующей гарантии недостаточна.",
     "Гарантия заменена. Обеспечение доведено до требуемого размера."),
)


def contract_examples(inn, company_name, *, closed, today):
    revision = 2 if closed else 1
    for label, completed, original_terms, updated_terms in CONTRACT_EXAMPLES:
        key = f"demo:contract:{label}"
        quote = f"Синтетический документ. {updated_terms if closed else original_terms}"
        record = RawRecord(source="Синтетический документ · условия контракта",
                           source_url=f"https://example.org/factscope-demo/contracts/{label}/{revision}",
                           source_record_id=f"{key}:{revision}", text=quote)
        candidate = Candidate(status="verified", event_key=key, revision=revision, inn=inn,
                              company_name=company_name, event_type=PROCUREMENT_CONTRACT, event_date=today,
                              evidence=quote, description=quote, reason="Контрольный вход и тестовая запись МСП",
                              attributes={"channel": "contract_snapshot", "contract_active": not completed,
                                          "contract_completed": completed, "company_role": "contractor",
                                          "demo": True})
        yield record, candidate


def run_demo(*, contract_terms=None):
    with engine.connect() as conn:
        if conn.scalar(text("SELECT current_database()")) not in {"factscope_test", "factscope_demo"}:
            raise RuntimeError("Контрольный адаптер DEV-01 требует БД factscope_test или factscope_demo")
    case = json.loads(CASES.read_text())[0]
    registry = case["registry"]
    expected = case["expected"]
    import_companies([Company(inn=registry["query"], name=expected["company_name"],
                              ogrn=registry["ogrn"], region=registry["region"],
                              category=registry["category"], as_of=registry["checked_on"])], control_dataset=True)
    if contract_terms is not None:
        examples = list(contract_examples(registry["query"], expected["company_name"],
                                          closed=contract_terms == "closed", today=date.today()))
        candidates = {record.source_record_id: candidate for record, candidate in examples}
        return process_queue(collect=lambda: (record for record, _ in examples),
                             extract=lambda _, record: candidates[record.source_record_id])
    doc = case["raw_document"]

    def extract(key, record):
        if (record.source_record_id != doc["document_id"] or record.text != doc["text"]
                or str(record.source_url) != doc["source"]["url"]):
            raise ValueError("Контрольный адаптер принимает только DEV-01")
        return EventCandidate(raw_record_id=key, event_key=case["procurement_number"],
                              identification="matched", verification="verified",
                              event_type=expected["event_type"], inn=expected["inn"],
                              company_name=expected["company_name"], event_date=case["event_date"],
                              description=doc["text"], reason=expected["reason"],
                              evidence=[Evidence(source_url=record.source_url, quote=expected["evidence"])])

    return process_queue(collect=lambda: [doc], extract=extract)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract-terms", choices=["open", "closed"],
                        help="Опубликовать открытые потребности или обработать их закрытие в новой редакции")
    print(run_demo(contract_terms=parser.parse_args().contract_terms))
