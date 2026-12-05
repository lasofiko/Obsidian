"""Загрузка публичных PDF-протоколов из списка TENDER_PROTOCOLS_FILE."""

import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from pydantic import BaseModel, TypeAdapter, ValidationError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from backend.models.contracts import RawDocument, Text
from backend.models.event import Source
from shared.contracts import RawRecord

DEFAULT_PROTOCOLS_FILE = Path(__file__).with_name("tender_protocols.json")
DOWNLOAD_TIMEOUT_SECONDS = 20
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 500


class ProtocolSource(BaseModel):
    document_id: Text
    source: Source


PROTOCOLS = TypeAdapter(list[ProtocolSource])


def collect_documents() -> Iterator[RawDocument | RawRecord]:
    """Загрузить протоколы и сохранить их исходные ID и URL для worker."""
    mode = os.environ.get("TENDER_SOURCE", "manifest")
    if mode == "gosplan":
        from collectors.gosplan import collect_protocol_records

        lookback = int(os.environ.get("GOSPLAN_LOOKBACK_DAYS", "7"))
        if lookback < 1:
            raise ValueError("GOSPLAN_LOOKBACK_DAYS должен быть положительным")
        since = datetime.now(timezone.utc) - timedelta(days=lookback)
        for record in collect_protocol_records(
            since=since, limit=int(os.environ.get("GOSPLAN_LIMIT", "50")),
            detail_budget=int(os.environ.get("GOSPLAN_DETAIL_BUDGET", "5")),
        ):
            yield record.as_queue_record()
        return
    if mode != "manifest":
        raise ValueError("TENDER_SOURCE должен быть manifest или gosplan")

    configured_file = os.environ.get("TENDER_PROTOCOLS_FILE")
    path = Path(configured_file) if configured_file else DEFAULT_PROTOCOLS_FILE
    try:
        protocols = PROTOCOLS.validate_json(path.read_bytes())
    except ValidationError:
        raise OSError("Некорректный формат манифеста протоколов") from None
    failures = []
    for protocol in protocols:
        url = str(protocol.source.url)
        try:
            text = _download_text(url)
        except OSError as exc:
            failures.append(f"{protocol.document_id}: {exc}")
            continue
        yield RawDocument(document_id=protocol.document_id, source=protocol.source, text=text)
    if failures:
        raise OSError("Не получены протоколы: " + "; ".join(failures[:5]))


def _download_text(url: str) -> str:
    return _pdf_text(download(url), url)


def download(url: str) -> bytes:
    try:
        with urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except HTTPError as exc:
        raise OSError(f"Ошибка загрузки документа (HTTP {exc.code})") from exc
    except (OSError, HTTPException) as exc:
        raise OSError(f"Ошибка загрузки документа ({type(exc).__name__})") from exc
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise OSError("Размер документа превышает 32 МиБ")
    return data


def _pdf_text(pdf_data: bytes, url: str) -> str:
    try:
        reader = PdfReader(BytesIO(pdf_data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise OSError("В протоколе более 500 страниц")
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except (PyPdfError, ValueError, KeyError, RecursionError) as exc:
        raise OSError("Не удалось прочитать PDF-протокол") from exc

    text = "\n\n".join(page for page in pages if page)
    if not text:
        raise OSError("В PDF-протоколе нет извлекаемого текста")
    return text
