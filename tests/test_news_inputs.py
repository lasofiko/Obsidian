"""News records reach the queue independently and retain actionable rejection reasons."""

import json
from datetime import date

import pytest

from backend.signal_inputs import extract_signal, news_records, official_records
from ml.entity_resolver import RegistryCompany, RegistryIndex
from shared.contracts import RawRecord

TODAY = date(2026, 2, 1)
NAME = "ООО «Пример»"
INN = "6163219921"
QUOTE = f"{NAME}, ИНН {INN}, 2026-01-15 расширило производство."
SOURCE = {"name": "Новости", "url": "https://example.org/news/1"}
EVENT = {
    "event_type": "production_expansion", "stage": "completed", "scope": "company",
    "company_name": NAME, "company_role": "main_company", "inn": INN,
    "event_date": "2026-01-15", "description": QUOTE, "evidence": QUOTE,
}


def _row(**value):
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


def _article(document_id, **changes):
    return _row(**({"document_id": document_id, "source": SOURCE, "text": QUOTE} | changes))


def _result(document_id, **changes):
    return _row(**({"document_id": document_id, "source": SOURCE, "status": "extracted",
                    "events": [EVENT], "diagnostics": []} | changes))


def test_news_archive_continues_after_corrupt_and_unlinked_rows(tmp_path, caplog):
    raw_path, result_path = tmp_path / "news.jsonl", tmp_path / "news-events.jsonl"
    raw_path.write_bytes(b'{\xff}\n' + _article("good") + _article("blank-source", source=SOURCE | {"name": " "})
                         + _article("changed-source", source=SOURCE | {"url": "https://example.org/other"})
                         + _article("incomplete").rstrip(b"\n"))
    result_path.write_bytes(_result("missing") + b'{invalid}\n' + _result("bad-schema", events=[{"scope": "bogus"}])
                            + _result("blank-source", source=SOURCE | {"name": " "}) + _result("changed-source")
                            + _result("good") + _result("good").rstrip(b"\n"))
    record, = list(news_records(raw_path, result_path))
    assert record.source_record_id.startswith("news:good:")
    assert record.metadata["news_event"]["evidence"] == QUOTE
    assert "news.jsonl:1" in caplog.text
    for line in range(1, 6):
        assert f"news-events.jsonl:{line}" in caplog.text
    assert "news-events.jsonl:7" not in caplog.text


def test_official_archive_continues_after_corrupt_and_wrong_type_rows(tmp_path, caplog):
    path = tmp_path / "official.jsonl"
    data = {"source": SOURCE["name"], "source_url": SOURCE["url"], "source_record_id": "id", "text": QUOTE}
    path.write_bytes(b'{invalid}\n' + _row(**data) + _row(**data, metadata={"document_type": "structured_signal"}).rstrip(b"\n"))
    record, = list(official_records(path))
    assert record.source_record_id == "id"
    assert "official.jsonl:1" in caplog.text and "official.jsonl:2" in caplog.text


@pytest.mark.parametrize(("changes", "text", "reason"), [
    ({"inn": 6163219921}, QUOTE, "формат"),
    ({"inn": None}, QUOTE, "ИНН"),
    ({"inn": "6163219922"}, QUOTE, "ИНН"),
    ({"company_name": "ООО Другое"}, QUOTE, "компанию"),
    ({"event_date": None}, QUOTE, "дат"),
    ({"event_date": "2026-01-13"}, QUOTE, "дат"),
    ({"evidence": "ООО Пример запустило цех."}, QUOTE, "цитат"),
    ({"stage": "planned"}, QUOTE, "Стадия"),
    ({"company_role": "customer"}, QUOTE, "роль"),
    ({"event_type": "tender_won"}, QUOTE, "первоисточник"),
    ({}, f"{QUOTE}\n\nТолько текст статьи.", "цитат"),
    ({}, f"Заголовок\n\nРекламодатель: {QUOTE}", "реклам"),
    ({"evidence": f"Рекламодатель: {QUOTE}"}, f"Заголовок\n\nРекламодатель: {QUOTE}", "реклам"),
])
def test_news_rejection_names_failed_check(changes, text, reason):
    record = RawRecord(source=SOURCE["name"], source_url=SOURCE["url"], source_record_id="news-test", text=text,
                       metadata={"document_type": "news_event", "news_event": EVENT | changes})
    result = extract_signal(record, RegistryIndex([RegistryCompany(INN, NAME)]), today=TODAY)
    assert result.status == "unverified"
    assert reason in result.reason
