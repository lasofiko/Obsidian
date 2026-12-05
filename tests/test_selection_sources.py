from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from backend.repositories import selection


@pytest.mark.parametrize(
    ("source", "expected_ids"),
    [
        (None, ["first", "second"]),
        ("ЕИС", ["first", "second"]),
        ("Дополнительный источник", ["first"]),
        ("Неизвестный источник", []),
    ],
)
def test_selection_preserves_requested_source_across_rows(monkeypatch, source, expected_ids):
    primary = {"name": "ЕИС", "url": "https://example.org/1"}
    linked = {"name": "Дополнительный источник", "url": "https://example.org/2"}
    rows = [
        {
            "payload": {
                "event_id": event_id,
                "inn": "6163219921",
                "company_name": "ООО Пример",
                "event_type": "construction_tender_won",
                "description": "Победа в закупке",
                "verification_status": "verified",
                "sources": [primary],
                "triggers": [{"type": "product", "rule_id": "tender_winner_credit",
                              "product": "Кредит на исполнение контракта", "reason": "Победа"}],
            },
            "company": {},
            "created_at": None,
            "event_id": event_id,
            "sources": [primary, linked] if event_id == "first" else [],
            "event_date": None,
            "evidence": [],
        }
        for event_id in ("first", "second")
    ]
    # PostgreSQL isn't required to exercise the selection's post-query filtering.
    # Return the same row shape as the SQL query, then use real risk enrichment.
    conn = Mock()
    conn.execute.return_value.mappings.return_value.all.return_value = rows
    conn.exec_driver_sql.return_value.all.return_value = []

    @contextmanager
    def connect():
        yield conn

    monkeypatch.setattr(selection.engine, "connect", connect)
    result = selection.select_events(source=source)
    assert [row["event_id"] for row in result] == expected_ids
    if "first" in expected_ids:
        assert result[0]["sources"] == [primary, linked]
