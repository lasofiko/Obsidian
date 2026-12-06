"""Контрольный адаптер DEV-01. Запускать в отдельном демонстрационном проекте Compose."""
import json
from pathlib import Path
from sqlalchemy import text

from backend.processing import process_queue
from backend.repositories.registry import engine, import_companies
from shared.contracts import Company, EventCandidate, Evidence

CASES = Path(__file__).resolve().parents[1] / "data/evaluation/development.json"


def run_demo():
    with engine.connect() as conn:
        if conn.scalar(text("SELECT current_database()")) not in {"factscope_test", "factscope_demo"}:
            raise RuntimeError("Контрольный адаптер DEV-01 требует БД factscope_test или factscope_demo")
    case = json.loads(CASES.read_text())[0]
    registry = case["registry"]
    expected = case["expected"]
    import_companies([Company(inn=registry["query"], name=expected["company_name"],
                              ogrn=registry["ogrn"], region=registry["region"],
                              category=registry["category"], as_of=registry["checked_on"])], control_dataset=True)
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
    print(run_demo())
