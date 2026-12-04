"""Проверка структуры и согласованности QA-данных без ML, API и БД."""

import json
from pathlib import Path
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parent


def load(name):
    with (ROOT / name).open(encoding="utf-8") as file:
        return json.load(file)


def valid_company_inn(inn):
    # В этой выборке только юридические лица с 10-значным ИНН.
    if not inn or len(inn) != 10 or not inn.isascii() or not inn.isdigit():
        return False
    coefficients = [2, 4, 10, 3, 5, 9, 4, 6, 8]
    total = sum(int(digit) * coefficient for digit, coefficient in zip(inn, coefficients))
    return total % 11 % 10 == int(inn[-1])


def main():
    development = load("development.json")
    holdout = load("holdout.json")
    cases = development + holdout

    assert len({case["case_id"] for case in cases}) == len(cases), "Повтор ID кейса"
    assert len({case["raw_document"]["document_id"] for case in cases}) == len(cases), "Повтор ID документа"
    dev_urls = {case["raw_document"]["source"]["url"] for case in development}
    qa_urls = {case["raw_document"]["source"]["url"] for case in holdout}
    assert not dev_urls & qa_urls, "Пересечение development и holdout по источникам"
    dev_procurements = {case["procurement_number"] for case in development if "procurement_number" in case}
    qa_procurements = {case["procurement_number"] for case in holdout if "procurement_number" in case}
    assert not dev_procurements & qa_procurements, "Пересечение по закупкам"

    for case in cases:
        case_id = case["case_id"]
        raw = case["raw_document"]
        expected = case["expected"]
        assert set(raw) == {"document_id", "source", "text"}, case_id
        assert raw["document_id"] and raw["source"]["name"] and raw["text"].strip(), case_id
        url = urlparse(raw["source"]["url"])
        assert url.scheme == "https" and url.netloc, case_id
        assert expected["reason"], case_id
        assert expected["status"] in {"verified", "unverified", "cancelled"}, case_id
        evidence = expected["evidence"]
        if evidence is not None:
            assert evidence in raw["text"], f"{case_id}: цитата отсутствует во фрагменте"

        if expected["status"] == "verified":
            inn = expected["inn"]
            assert valid_company_inn(inn) and inn in raw["text"], case_id
            assert case["registry"]["found"] and case["registry"]["query"] == inn, case_id
            assert expected["company_name"] and evidence, case_id
            assert expected["event_type"] == "construction_tender_won", case_id
            assert expected["trigger_rule_ids"] == ["tender_winner_credit"], case_id
            assert expected["published_event_count"] == 1, case_id
        else:
            assert not expected["trigger_rule_ids"], case_id
            assert expected["published_event_count"] == 0, case_id

    print(f"PASS: {len(development)} development + {len(holdout)} holdout = {len(cases)} кейсов")
    print("Проверены JSON, уникальность ID, отсутствие пересечения закупок и URL, цитаты, контрольные цифры ИНН и метки.")
    print("ML, API, содержание полных документов и текущая доступность внешних источников этим скриптом не проверяются.")


if __name__ == "__main__":
    main()
