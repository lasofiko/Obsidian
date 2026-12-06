from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from collectors.gosplan import Participant, ProtocolRecord
from collectors.news_storage import RawNews
from ml.news_parser import NewsResult
from ml.news_verification import RECHECK_SECONDS, Verification, verify_pending_tenders
from ml.test_extractor import COMPANY, INN, PURCHASE, RAD_TEXT


def _records(path, source_quote=None):
    quote = f'{COMPANY} признан победителем закупки № {PURCHASE}.'
    article = RawNews(document_id="news-1", source={"name": "Новости", "url": "https://news.example/1"},
                      text=f"Итоги закупки\n\n{quote}")
    result = NewsResult.model_validate({
        "document_id": article.document_id, "source": article.source,
        "status": "extracted", "events": [{
            "event_type": "tender_won", "stage": "completed", "scope": "company",
            "company_name": COMPANY, "company_role": "main_company",
            "description": quote, "evidence": source_quote or quote,
        }], "diagnostics": [],
    })
    for name, row in (("news.jsonl", article), ("news-events.jsonl", result)):
        (path / name).write_text(row.model_dump_json() + "\n", encoding="utf-8")
    issued = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
    final = ProtocolRecord(
        raw_document={"document_id": "final-1", "source": {"name": "ЭТП РАД",
                      "url": "https://tender.lot-online.ru/etp/downloadppf?uuid=final"}, "text": RAD_TEXT},
        source_id="final", purchase_number=PURCHASE, protocol_number=PURCHASE + "-1",
        revision="1", kind="final", published_at=issued, received_at=issued, event_date=None,
        participants=[Participant(role="winner", name=COMPANY, inn=INN, lot_number="1")],
        attachment_urls=[], representation="pdf",
    )
    return final


def _assessment(path):
    return Verification.model_validate_json((path / "news-verification.jsonl").read_text(encoding="utf-8"))


def test_rechecks_original_news_then_tender_and_drops_old_proof_when_cancelled(tmp_path, monkeypatch):
    final = _records(tmp_path)
    monkeypatch.setattr("ml.news_verification.time.time", lambda: 100)
    lookup = Mock(return_value=[final])
    verify_pending_tenders(tmp_path, lookup=lookup)
    assert _assessment(tmp_path).status == "confirmed"
    proof = _assessment(tmp_path).proof
    assert proof.inn == INN and proof.source == final.raw_document.source and proof.quote in RAD_TEXT
    verify_pending_tenders(tmp_path, lookup=lookup)
    lookup.assert_called_once_with(PURCHASE)

    lookup.return_value.append(final.model_copy(update={
        "kind": "cancellation", "published_at": final.published_at + timedelta(hours=1),
    }))
    monkeypatch.setattr("ml.news_verification.time.time", lambda: 101 + RECHECK_SECONDS)
    verify_pending_tenders(tmp_path, lookup=lookup)
    assessment = _assessment(tmp_path)
    assert assessment.status == "unconfirmed" and assessment.proof is None
    assert "отмена" in assessment.reason


def test_unquoted_number_does_not_trigger_lookup_and_source_failure_stays_retryable(tmp_path):
    quote = f'{COMPANY} признан победителем закупки № 32616569648.'
    final = _records(tmp_path, quote)
    lookup = Mock(side_effect=OSError("HTTP 429"))
    verify_pending_tenders(tmp_path, lookup=lookup)
    assert _assessment(tmp_path).status == "unconfirmed"
    assert "цитата" in _assessment(tmp_path).reason
    lookup.assert_not_called()

    (tmp_path / "news-verification.jsonl").unlink()
    _records(tmp_path)
    verify_pending_tenders(tmp_path, lookup=lookup)
    lookup.assert_called_once_with(final.purchase_number)
    assert _assessment(tmp_path).status == "source_unavailable"
    assert _assessment(tmp_path).proof is None
