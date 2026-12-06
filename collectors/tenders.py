"""Загрузка публичных PDF-протоколов из списка TENDER_PROTOCOLS_FILE."""

import hashlib
import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.request import urlopen

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, TypeAdapter, ValidationError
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
    format: Literal["pdf", "docx"] = "pdf"
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    published_at: AwareDatetime | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


PROTOCOLS = TypeAdapter(list[ProtocolSource])


def collect_documents() -> Iterator[RawDocument | RawRecord]:
    """Загрузить протоколы и сохранить их исходные ID и URL для worker."""
    mode = os.environ.get("TENDER_SOURCE", "manifest")
    configured_file = os.environ.get("TENDER_PROTOCOLS_FILE")
    source_error = None
    if mode == "gosplan":
        from collectors.gosplan import collect_protocol_records

        lookback = int(os.environ.get("GOSPLAN_LOOKBACK_DAYS", "7"))
        if lookback < 1:
            raise ValueError("GOSPLAN_LOOKBACK_DAYS должен быть положительным")
        since = datetime.now(timezone.utc) - timedelta(days=lookback)
        try:
            for record in collect_protocol_records(
                since=since, limit=int(os.environ.get("GOSPLAN_LIMIT", "50")),
                detail_budget=int(os.environ.get("GOSPLAN_DETAIL_BUDGET", "5")),
            ):
                yield record.as_queue_record()
        except OSError as exc:
            if not configured_file:
                raise
            source_error = exc
        else:
            return
    elif mode != "manifest":
        raise ValueError("TENDER_SOURCE должен быть manifest или gosplan")

    path = Path(configured_file) if configured_file else DEFAULT_PROTOCOLS_FILE
    try:
        yield from _collect_manifest(path)
    except OSError as exc:
        if source_error:
            raise OSError(f"ГосПлан недоступен. Ошибка резервного списка: {exc}") from source_error
        raise
    if source_error:
        raise OSError(f"ГосПлан недоступен. Обработан резервный список протоколов. {source_error}") from source_error


def _collect_manifest(path: Path) -> Iterator[RawDocument | RawRecord]:
    try:
        protocols = PROTOCOLS.validate_json(path.read_bytes())
    except ValidationError:
        raise OSError("Некорректный формат манифеста протоколов") from None
    failures = []
    for spec in protocols:
        try:
            text = _manifest_text(spec, path.parent / "procurement-corpus")
        except OSError as exc:
            failures.append(f"{spec.document_id}: {exc}")
            continue
        if spec.metadata or spec.published_at:
            yield RawRecord(source=spec.source.name, source_url=spec.source.url, source_record_id=spec.document_id,
                            text=text, published_at=spec.published_at, metadata=spec.metadata)
        else:
            yield RawDocument(document_id=spec.document_id, source=spec.source, text=text)
    if failures:
        raise OSError("Не получены протоколы: " + "; ".join(failures[:5]))


def _download_text(url: str) -> str:
    return _pdf_text(download(url), url)


def _manifest_text(spec: ProtocolSource, originals_dir: Path | None = None) -> str:
    url = str(spec.source.url)
    if "protocol" in spec.metadata and spec.sha256 is None:
        raise OSError("Для протокола с метаданными укажите SHA-256 исходного файла")
    if spec.format == "pdf" and spec.sha256 is None:
        return _download_text(url)
    original = originals_dir / f"{spec.sha256}.{spec.format}" if originals_dir and spec.sha256 else None
    if original is not None and original.is_file():
        with original.open("rb") as file:
            payload = file.read(MAX_DOWNLOAD_BYTES + 1)
        if len(payload) > MAX_DOWNLOAD_BYTES:
            raise OSError("Размер сохранённого документа превышает 32 МиБ")
    else:
        payload = download(url)
    if spec.sha256 and hashlib.sha256(payload).hexdigest() != spec.sha256:
        raise OSError("SHA-256 протокола не совпадает с манифестом")
    if spec.format == "docx":
        from collectors.gosplan import _docx_text

        return _docx_text(payload, url)
    return _pdf_text(payload, url)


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
