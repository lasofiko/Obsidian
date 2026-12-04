"""Загрузка публичных PDF-протоколов из списка TENDER_PROTOCOLS_FILE."""

import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.request import urlopen

from pydantic import BaseModel, TypeAdapter
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from backend.models.contracts import RawDocument, Text
from backend.models.event import Source
from shared.contracts import RawRecord

DEFAULT_PROTOCOLS_FILE = Path(__file__).with_name("tender_protocols.json")
DOWNLOAD_TIMEOUT_SECONDS = 20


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
    protocols = PROTOCOLS.validate_json(path.read_bytes())
    for protocol in protocols:
        url = str(protocol.source.url)
        text = _download_text(url)
        yield RawDocument(document_id=protocol.document_id, source=protocol.source, text=text)


def _download_text(url: str) -> str:
    return _pdf_text(download(url), url)


def download(url: str) -> bytes:
    try:
        with urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            return response.read()
    except (OSError, HTTPException) as exc:
        raise OSError(f"Не удалось загрузить {url}: {exc}") from exc


def _pdf_text(pdf_data: bytes, url: str) -> str:
    try:
        reader = PdfReader(BytesIO(pdf_data))
        pages = [page.extract_text().strip() for page in reader.pages]
    except PyPdfError as exc:
        raise OSError(f"Не удалось прочитать PDF-протокол {url}") from exc

    text = "\n\n".join(page for page in pages if page)
    if not text:
        raise OSError(f"В PDF-протоколе нет извлекаемого текста {url}")
    return text
