"""Синтетический вход для проверки backend без сборщика и ML команды."""
import argparse

from backend.pipeline import run_once
from backend.repositories.registry import engine
from backend.runtime import require_control_database

TEXT = "ООО «Пример» выиграло строительный тендер № 42."
CANCEL = "Решение о победителе строительного тендера № 42 отменено."


def inputs(scenario):
    def collect():
        if scenario == "unavailable":
            raise ConnectionError("Демо: источник временно недоступен")
        return [{"document_id": f"demo-42-{scenario}",
                 "source": {"name": "Демо-протокол", "url": "https://example.org/tenders/42"},
                 "text": CANCEL if scenario == "cancelled" else TEXT}]

    def extract(document):
        if scenario == "unverified":
            return {"status": "unverified", "reason": "ИНН победителя не подтверждён в тестовом реестре"}
        common = {"event_key": "demo:42:1", "evidence": document.text}
        if scenario == "cancelled":
            return {**common, "status": "cancelled", "revision": 2, "reason": CANCEL}
        return {**common, "status": "verified", "revision": 1,
                "reason": "ИНН победителя совпал с тестовой записью МСП",
                "event_type": "construction_tender_won", "inn": "7700000000",
                "company_name": "ООО «Пример»", "description": TEXT}

    return collect, extract


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=["verified", "unverified", "cancelled", "unavailable"])
    collect, extract = inputs(parser.parse_args().scenario)
    with engine.connect() as conn:
        require_control_database(conn)
    print("Демо. Новых публикаций:", run_once(collect=collect, extract=extract))
