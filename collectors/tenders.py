"""Сбор итоговых протоколов закупок и чтение сохранённых документов."""

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, TypeAdapter, ValidationError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from backend.models.contracts import RawDocument, Text
from backend.models.event import Source
from shared.contracts import RawRecord

DEFAULT_PROTOCOLS_FILE = Path(__file__).with_name("tender_protocols.json")
DEFAULT_EIS_STUB_FILE = Path(__file__).with_name("eis_stub_records.jsonl")
DEFAULT_DOWNLOAD_CACHE = Path(__file__).resolve().parents[1] / "data/processed/eis223"
DOWNLOAD_TIMEOUT_SECONDS = 20
DEFAULT_RETRY_SECONDS = 300
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 500


class TenderPdfWithoutText(OSError):
    """PDF не содержит извлекаемого текста."""


class TenderRateLimited(OSError):
    def __init__(self, url: str, retry_at: datetime, retry_after: str | None):
        self.url = url
        self.retry_at = retry_at
        self.retry_after = retry_after
        super().__init__(f"HTTP 429 от {url}. Повтор после {retry_at.isoformat()}")


# Both procurement adapters must recognize the same OCR-required condition.
PDFWithoutText = TenderPdfWithoutText


def _http_rate_limit(url: str, error: HTTPError) -> TenderRateLimited:
    headers = error.headers or {}
    retry_after = next((value.strip() for key, value in headers.items() if key.lower() == "retry-after"), None)
    now = datetime.now(timezone.utc)
    retry_at = now + timedelta(seconds=DEFAULT_RETRY_SECONDS)
    if retry_after:
        try:
            if retry_after.isascii() and retry_after.isdecimal():
                retry_at = now + timedelta(seconds=int(retry_after))
            else:
                date = parsedate_to_datetime(retry_after)
                retry_at = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            pass
    return TenderRateLimited(error.geturl() or url, max(retry_at, now + timedelta(seconds=1)), retry_after)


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
    if os.environ.get("TENDER_MAGADAN_ENABLED") != "1" or os.environ.get("TENDER_SOURCE") in {"magadan", "eis_stub"}:
        yield from _primary_documents()
        return

    from collectors.procurement_sources import collect_magadan

    errors = []
    for source in (_primary_documents, collect_magadan):
        try:
            yield from source()
        except OSError as exc:
            errors.append(str(exc))
    if errors:
        raise OSError("; ".join(errors))


def _primary_documents() -> Iterator[RawDocument | RawRecord]:
    mode = os.environ.get("TENDER_SOURCE", "manifest")
    if mode == "eis_stub":
        configured_stub = os.environ.get("EIS_STUB_RECORDS_FILE")
        yield from _read_eis_stub(Path(configured_stub) if configured_stub else DEFAULT_EIS_STUB_FILE)
        return
    if mode == "magadan":
        from collectors.procurement_sources import collect_magadan

        yield from collect_magadan()
        return
    configured_file = os.environ.get("TENDER_PROTOCOLS_FILE")
    source_error = None
    if mode == "gosplan":
        from collectors.gosplan import DEFAULT_MAX_PAGES, collect_protocol_records

        lookback = int(os.environ.get("GOSPLAN_LOOKBACK_DAYS", "7"))
        if lookback < 1:
            raise ValueError("GOSPLAN_LOOKBACK_DAYS должен быть положительным")
        since = datetime.now(timezone.utc) - timedelta(days=lookback)
        try:
            for record in collect_protocol_records(
                since=since, limit=int(os.environ.get("GOSPLAN_LIMIT", "50")),
                detail_budget=int(os.environ.get("GOSPLAN_DETAIL_BUDGET", "5")),
                max_pages=int(os.environ.get("GOSPLAN_MAX_PAGES", str(DEFAULT_MAX_PAGES))),
            ):
                yield record.as_queue_record()
        except OSError as exc:
            if not configured_file:
                raise
            source_error = exc
        else:
            return
    elif mode != "manifest":
        raise ValueError("TENDER_SOURCE должен быть manifest, gosplan, eis_stub или magadan")

    path = Path(configured_file) if configured_file else DEFAULT_PROTOCOLS_FILE
    try:
        yield from _collect_manifest(path)
    except OSError as exc:
        if source_error:
            raise OSError(f"ГосПлан недоступен. Ошибка резервного списка: {exc}") from source_error
        raise
    if source_error:
        raise OSError(f"ГосПлан недоступен. Обработан резервный список протоколов. {source_error}") from source_error


def _read_eis_stub(path: Path) -> list[RawRecord]:
    records = []
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                records.append(RawRecord.model_validate_json(line))
            except ValidationError:
                raise OSError(f"Некорректная запись заглушки ЕИС в {path}, строка {number}") from None
    return records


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


def _download_text(url: str, *, document_id: str) -> str:
    return protocol_pdf_text(download(url), url, document_id)


def _manifest_text(spec: ProtocolSource, originals_dir: Path | None = None) -> str:
    url = str(spec.source.url)
    if "protocol" in spec.metadata and spec.sha256 is None:
        raise OSError("Для протокола с метаданными укажите SHA-256 исходного файла")
    if spec.format == "pdf" and spec.sha256 is None:
        return _download_text(url, document_id=spec.document_id)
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
    return protocol_pdf_text(payload, url, spec.document_id)


def _write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def protocol_pdf_text(payload: bytes, url: str, document_id: str, *, cache_dir: Path | None = None) -> str:
    try:
        return _pdf_text(payload, url)
    except PDFWithoutText as exc:
        cache_dir = cache_dir or Path(os.environ.get("GOSPLAN_CACHE_DIR") or DEFAULT_DOWNLOAD_CACHE)
        directory = cache_dir / "ocr"
        digest = hashlib.sha256(payload).hexdigest()
        provenance = json.dumps({
            "document_id": document_id, "source_url": url, "sha256": digest,
        }, ensure_ascii=False).encode("utf-8")
        _write_bytes(directory / f"{digest}.pdf", payload)
        _write_bytes(directory / f"{hashlib.sha256(provenance).hexdigest()}.json", provenance)
        raise PDFWithoutText(f"{exc}. Оригинал сохранён для OCR: {digest}.pdf") from exc


def download(url: str, *, cache_dir: Path | None = None, headers: dict[str, str] | None = None) -> bytes:
    """Keep the upstream pause across passes, including manifest downloads on the same host."""
    cache_dir = cache_dir or Path(os.environ.get("GOSPLAN_CACHE_DIR") or DEFAULT_DOWNLOAD_CACHE)
    host = urlsplit(url).hostname
    if not host:
        raise OSError("Не указан хост документа")
    cache = cache_dir / ".http"
    cache.mkdir(parents=True, exist_ok=True)
    state = cache / f"{host}.json"
    with state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            saved = json.loads(state.read_bytes())
        except FileNotFoundError:
            saved = None
        if saved:
            retry_at = datetime.fromisoformat(saved["retry_at"])
            if retry_at > datetime.now(timezone.utc):
                raise TenderRateLimited(saved["url"], retry_at, saved["retry_after"])
        try:
            return _download(url, headers)
        except TenderRateLimited as exc:
            temporary = state.with_suffix(".tmp")
            temporary.write_text(json.dumps({
                "url": exc.url,
                "retry_at": exc.retry_at.isoformat(),
                "retry_after": exc.retry_after,
            }), encoding="utf-8")
            temporary.replace(state)
            raise


def _download(url: str, headers: dict[str, str] | None = None) -> bytes:
    request: str | Request = url
    if headers:
        request = Request(url)
        for key, value in headers.items():
            request.add_unredirected_header(key, value)
    try:
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except HTTPError as exc:
        try:
            if exc.code == 429:
                raise _http_rate_limit(url, exc) from exc
            raise OSError(f"Ошибка загрузки документа (HTTP {exc.code})") from exc
        finally:
            exc.close()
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
        raise TenderPdfWithoutText("В PDF-протоколе нет извлекаемого текста")
    return text
