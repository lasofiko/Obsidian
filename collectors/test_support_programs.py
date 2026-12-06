from datetime import datetime

from collectors import support_programs as source


def test_official_card_with_trailing_space_and_timezone(monkeypatch):
    title = ("Приказ Департамента от 6 ноября 2026 г. № П-18-12-237/26 "
             "«О проведении отбора в 2026 году получателей грантов из бюджета "
             "города Москвы среди участников инновационного кластера» ")
    attachment = "/upload/documents/files/test/order.pdf"
    card = {"title": title, "id": 352648220, "institution_id": source.INSTITUTION_ID, "number": "П-18-12-237/26",
            "date_published": "2026-11-06T12:18:00Z", "attachments": [{"name": title.strip(), "url": attachment}]}
    monkeypatch.setattr(source, "_document_cards", lambda pages: [card])
    monkeypatch.setattr(source, "_read_json", lambda url: (card, "a" * 64))
    monkeypatch.setattr(source, "_download", lambda url, max_bytes: b"fixture PDF")
    monkeypatch.setattr(source, "_pdf_text", lambda *args: "Текст приказа")
    record, = source.collect_support_programs()
    assert record.title == record.metadata["support_program"]["title"] == title.strip()
    assert record.published_at == datetime(2026, 11, 6, 15, 18, tzinfo=source.MOSCOW)
    assert str(record.source_url) == source.ORIGIN + attachment


def test_recent_amendment_to_older_tracked_selection(monkeypatch):
    title = ("Приказ Департамента от 18 ноября 2026 г. № П-18-12-249/26 "
             "«О внесении изменений в приказ Департамента от 6 ноября 2026 г. № П-18-12-237/26»")
    monkeypatch.setattr(source, "_document_cards", lambda pages: [{"id": 353473220, "title": title}])
    monkeypatch.setattr(source, "_read_record", lambda card_id, title, kind: (card_id, kind))
    assert list(source.collect_support_programs()) == []
    assert list(source.collect_support_programs(tracked_orders=["П-18-12-237/26"])) == [(353473220, "amendment")]
