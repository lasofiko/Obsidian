"""Материализация контрольного корпуса закупок и выборки из снимка ФНС."""

import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from bs4 import BeautifulSoup
from pydantic import AwareDatetime, Field, JsonValue, TypeAdapter

from backend.models.contracts import RawDocument
from collectors import fns
from collectors.gosplan import _docx_text
from collectors.tenders import ProtocolSource, _pdf_text, download
from shared.contracts import Company, Inn, RawRecord

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = Path(__file__).with_name("procurement_corpus.json")
DEFAULT_RAW = ROOT / "data/raw/procurement-corpus"
DEFAULT_OUTPUT = ROOT / "data/processed/procurement-corpus"
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class DocumentSpec(ProtocolSource):
    format: Literal["pdf", "docx", "html"]
    sha256: Sha256
    collected_at: AwareDatetime
    published_at: AwareDatetime | None = None
    content_selector: str | None = None
    required_text: list[str] = Field(default_factory=list)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @property
    def original_name(self) -> str:
        return f"{self.sha256}.{self.format}"


DOCUMENTS = TypeAdapter(list[DocumentSpec])
IDENTIFIERS = TypeAdapter(list[Inn])


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        staging = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


def _original_bytes(spec: DocumentSpec, raw_dir: Path, offline: bool) -> bytes:
    path = raw_dir / spec.original_name
    if path.is_file():
        payload = path.read_bytes()
    elif offline:
        raise OSError(f"Отсутствует оригинал {spec.document_id}: {path}")
    else:
        payload = download(str(spec.source.url))
    if hashlib.sha256(payload).hexdigest() != spec.sha256:
        raise OSError(f"SHA-256 не совпадает для {spec.document_id}: {spec.source.url}")
    return payload


def _document(spec: DocumentSpec, payload: bytes) -> RawDocument:
    url = str(spec.source.url)
    if spec.format == "pdf":
        text = _pdf_text(payload, url)
    elif spec.format == "docx":
        text = _docx_text(payload, url)
    else:
        page = BeautifulSoup(payload, "html.parser")
        content = page.select_one(spec.content_selector) if spec.content_selector else page.body
        if content is None:
            raise OSError(f"Отсутствует содержимое документа: {url}")
        for element in content.select("script, style, template, noscript"):
            element.decompose()
        text = content.get_text("\n", strip=True)
    normalized = " ".join(text.split())
    if not normalized or any(" ".join(phrase.split()) not in normalized for phrase in spec.required_text):
        raise OSError(f"Содержимое документа не прошло проверку: {url}")
    return RawDocument(document_id=spec.document_id, source=spec.source, text=text)


def build_corpus(manifest: Path, raw_dir: Path, output: Path, *, offline: bool = False) -> int:
    specs = DOCUMENTS.validate_json(manifest.read_bytes())
    if not specs:
        raise ValueError("Манифест корпуса пуст")
    seen: dict[tuple[str, str], DocumentSpec] = {}
    records = []
    for spec in specs:
        key = (spec.source.name, spec.document_id)
        if key in seen:
            if seen[key] != spec:
                raise ValueError(f"В манифесте конфликтуют записи {key}")
            continue
        seen[key] = spec
        payload = _original_bytes(spec, raw_dir, offline)
        document = _document(spec, payload)
        original = raw_dir / spec.original_name
        if not original.exists():
            _write(original, payload)
        records.append(RawRecord(
            source=document.source.name,
            source_url=document.source.url,
            source_record_id=document.document_id,
            text=document.text,
            published_at=spec.published_at,
            collected_at=spec.collected_at,
            metadata={**spec.metadata, "archive": {"sha256": spec.sha256, "format": spec.format}},
        ))
    _write(output, _jsonl(records))
    return len(records)


def export_registry(inns: list[str], database: Path, output_dir: Path) -> dict:
    identifiers = sorted(set(IDENTIFIERS.validate_python(inns)))
    if not identifiers:
        raise ValueError("Укажите хотя бы один ИНН")
    companies, absent = [], []
    with fns._read_database(database.resolve()) as connection:
        connection.execute("BEGIN")
        row = connection.execute("SELECT report FROM snapshot").fetchone()
        if row is None:
            raise ValueError("В SQLite отсутствует отчёт о снимке ФНС")
        report = json.loads(row["report"])
        as_of = date.fromisoformat(report["version"])
        for inn in identifiers:
            entry = connection.execute("SELECT * FROM companies WHERE inn = ?", (inn,)).fetchone()
            if entry is None:
                absent.append(inn)
                continue
            company = fns._company_from_row(entry)
            organization = company.kind == "organization"
            companies.append(Company(
                inn=inn, name=company.short_name or company.name,
                ogrn=company.ogrn if organization else None,
                ogrnip=None if organization else company.ogrn,
                region=company.region_name or company.region_code,
                main_okved=company.primary_okved, additional_okveds=list(company.additional_okved),
                category=company.category_code, as_of=as_of,
            ))
    coverage = {
        "scope": "selected_inns",
        "source_url": "https://www.nalog.gov.ru/opendata/7707329152-rsmp/",
        "as_of": as_of.isoformat(), "archive": report["archive"], "sha256": report["sha256"],
        "snapshot_records": report["saved"],
        "found": [company.inn for company in companies], "absent_from_snapshot": absent,
    }
    _write(output_dir / "companies.jsonl", _jsonl(companies))
    _write(output_dir / "registry-coverage.json", (json.dumps(coverage, indent=2) + "\n").encode())
    return coverage


def _jsonl(records: list[Company] | list[RawRecord]) -> bytes:
    return "".join(record.model_dump_json() + "\n" for record in records).encode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="Собрать RawRecord JSONL по манифесту")
    collect.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    collect.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW)
    collect.add_argument("--output", type=Path, default=DEFAULT_OUTPUT / "documents.jsonl")
    collect.add_argument("--offline", action="store_true", help="Читать только сохранённые оригиналы")
    registry = commands.add_parser("registry", help="Выгрузить проверенные записи по заданным ИНН")
    registry.add_argument("--db", type=Path, default=fns._database_path(None))
    registry.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    registry.add_argument("inn", nargs="+")
    args = parser.parse_args()
    if args.command == "collect":
        count = build_corpus(args.manifest, args.raw_dir, args.output, offline=args.offline)
        print(json.dumps({"documents": count, "output": str(args.output)}, ensure_ascii=False))
    else:
        print(json.dumps(export_registry(args.inn, args.db, args.output_dir), ensure_ascii=False))


if __name__ == "__main__":
    main()
