import hashlib
import json

import pytest

from collectors import fns
from collectors.procurement_corpus import build_corpus, export_registry
from shared.contracts import Company, RawRecord


def test_corpus_repeat_and_corrupt_update(tmp_path, monkeypatch):
    # Синтетическая HTML-страница только для проверки поведения файлового импорта.
    page = "<main><p>Тестовая закупка</p><p>Условия участия</p></main>".encode()
    spec = {
        "document_id": "test-notice:1",
        "source": {"name": "Проверка", "url": "https://example.test/notice"},
        "format": "html",
        "sha256": hashlib.sha256(page).hexdigest(),
        "collected_at": "2026-12-05T00:00:00Z",
        "content_selector": "main",
        "required_text": ["Условия участия"],
        "metadata": {"notice": {"revision": "1"}},
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([spec, spec]), encoding="utf-8")
    raw = tmp_path / "raw"
    output = tmp_path / "output" / "documents.jsonl"
    requests = []

    def download(url):
        requests.append(url)
        return page

    monkeypatch.setattr("collectors.procurement_corpus.download", download)
    assert build_corpus(manifest, raw, output) == 1
    assert requests == ["https://example.test/notice"]
    original, = list(raw.iterdir())
    first_output = output.read_bytes()
    record = RawRecord.model_validate_json(first_output)
    assert record.text == "Тестовая закупка\nУсловия участия"
    assert record.metadata["notice"]["revision"] == "1"
    assert build_corpus(manifest, raw, output, offline=True) == 1
    assert output.read_bytes() == first_output

    original.write_bytes(b"<h1>Invalid response</h1>")
    with pytest.raises(OSError, match="SHA-256"):
        build_corpus(manifest, raw, output, offline=True)
    assert output.read_bytes() == first_output


def test_registry_export_labels_scope_and_excludes_absence(tmp_path):
    import sqlite3

    database = tmp_path / "snapshot.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(fns.SCHEMA)
        connection.execute(fns.INSERT_COMPANY, (
            "9900000024", "organization", "УЧЕБНОЕ ООО", "УЧЕБНОЕ ООО", None, "99", "Учебный регион",
            "43.21", '["41.20"]', "2",
        ))
        connection.execute("INSERT INTO snapshot VALUES (?)", (json.dumps({
            "version": "2026-11-10", "archive": "test-only.zip", "sha256": "0" * 64, "saved": 1,
        }),))

    coverage = export_registry(["9900000024", "9900000031", "9900000024"], database, tmp_path)
    assert coverage["scope"] == "selected_inns"
    assert coverage["found"] == ["9900000024"]
    assert coverage["absent_from_snapshot"] == ["9900000031"]
    company = Company.model_validate_json((tmp_path / "companies.jsonl").read_bytes())
    assert company.as_of.isoformat() == coverage["as_of"] == "2026-11-10"
    assert (company.category, company.main_okved, company.additional_okveds) == ("2", "43.21", ["41.20"])
