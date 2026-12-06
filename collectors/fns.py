"""Импорт официального ZIP реестра МСП и поиск по ИНН, названию и ОКВЭД."""

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from fcntl import LOCK_EX, flock
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

DEFAULT_DATABASE = Path(__file__).resolve().parents[1] / "data/processed/msp.sqlite3"
ARCHIVE_NAME = re.compile(r"data-([0-9]{8})-structure-[0-9]{8}\.zip", re.IGNORECASE)
INN = re.compile(r"(?:[0-9]{10}|[0-9]{12})")
OKVED = re.compile(r"[0-9]{2}(?:\.(?:[0-9]|[0-9]{2}(?:\.[0-9]{1,2})?))?")
NAME_SEPARATORS = re.compile(r"[\W_]+")
LEGAL_FORM_PREFIX = re.compile(
    r"^(?:общество с ограниченной ответственностью|индивидуальный предприниматель|"
    r"(?:(?:публичное|непубличное|открытое|закрытое) )?акционерное общество|"
    r"ооо|ип|ао|пао|нао|оао|зао)(?: |$)"
)
BATCH_SIZE = 10_000
SEARCH_SCHEMA_VERSION = 1
logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE companies (
    inn TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT,
    short_name TEXT,
    ogrn TEXT,
    region_code TEXT,
    region_name TEXT,
    primary_okved TEXT,
    additional_okved TEXT,
    category_code TEXT
) WITHOUT ROWID;
CREATE TABLE snapshot (report TEXT NOT NULL);
"""
INSERT_COMPANY = """
INSERT INTO companies (inn, kind, name, short_name, ogrn, region_code, region_name,
                       primary_okved, additional_okved, category_code)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(inn) DO NOTHING
"""


@dataclass(frozen=True)
class Company:
    inn: str
    kind: str
    name: str | None
    short_name: str | None
    ogrn: str | None
    region_code: str | None
    region_name: str | None
    primary_okved: str | None
    additional_okved: tuple[str, ...]
    category_code: str | None


def _database_path(database: str | Path | None) -> Path:
    return Path(database or os.environ.get("MSP_DB_PATH") or DEFAULT_DATABASE).resolve()


@contextmanager
def _read_database(path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"Сначала импортируйте реестр МСП в {path}")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        yield connection


def _company_from_row(row: sqlite3.Row) -> Company:
    values = dict(row)
    extra_codes = values["additional_okved"]
    values["additional_okved"] = tuple(json.loads(extra_codes)) if extra_codes else ()
    return Company(**values)


def lookup_company(inn: str, *, database: str | Path | None = None,
                   snapshot_version: str | None = None) -> Company | None:
    """Найти запись по ИНН. Для отсутствующего ИНН вернуть None."""
    if not isinstance(inn, str) or not INN.fullmatch(inn):
        raise ValueError("ИНН должен быть строкой из 10 или 12 цифр")
    with _read_database(_database_path(database)) as connection:
        if snapshot_version is not None:
            snapshot = connection.execute("SELECT report FROM snapshot").fetchone()
            if not snapshot or json.loads(snapshot["report"]).get("version") != snapshot_version:
                return None
        row = connection.execute("SELECT * FROM companies WHERE inn = ?", (inn,)).fetchone()
    return _company_from_row(row) if row is not None else None


def _normalize_name(name: str | None) -> str | None:
    if not name:
        return None
    name = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    words = NAME_SEPARATORS.sub(" ", name).strip()
    return LEGAL_FORM_PREFIX.sub("", words) or None


def _has_search_indexes(connection: sqlite3.Connection) -> bool:
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    return version >= SEARCH_SCHEMA_VERSION


def _require_search_indexes(connection: sqlite3.Connection) -> None:
    if not _has_search_indexes(connection):
        raise RuntimeError("Создайте индексы командой python -m collectors.fns index-search")


def find_companies_by_name(name: str, *, database: str | Path | None = None) -> list[Company]:
    """Вернуть всех кандидатов по полному или сокращённому названию, либо ФИО ИП."""
    key = _normalize_name(name)
    if key is None:
        raise ValueError("Укажите название компании или ФИО ИП")
    with _read_database(_database_path(database)) as connection:
        _require_search_indexes(connection)
        rows = connection.execute("""
            SELECT companies.* FROM company_names JOIN companies USING (inn)
            WHERE name_key = ? ORDER BY inn
        """, (key,))
        return [_company_from_row(row) for row in rows]


def find_companies_by_okved(
    code: str,
    *,
    include_descendants: bool = False,
    region_code: str | None = None,
    category_code: str | None = None,
    database: str | Path | None = None,
) -> Generator[Company, None, None]:
    """Выбрать компании по основному или дополнительному ОКВЭД, по одному разу на ИНН."""
    if not isinstance(code, str) or not OKVED.fullmatch(code):
        raise ValueError("Укажите код ОКВЭД в формате, например, 43 или 43.21")
    if include_descendants:
        matches = "SELECT DISTINCT inn FROM company_activities WHERE code >= ? AND code < ?"
        # У 43.2 потомки 43.20–43.29, у 43.21 — коды, начинающиеся с 43.21.
        last_segment = code.rsplit(".", 1)[-1]
        upper = code[:-1] + chr(ord(code[-1]) + 1) if len(last_segment) == 1 else code + "/"
        params = [code, upper]
    else:
        matches = "SELECT inn FROM company_activities WHERE code = ?"
        params = [code]
    filters = []
    if region_code is not None:
        filters.append("companies.region_code = ?")
        params.append(region_code)
    if category_code is not None:
        filters.append("companies.category_code = ?")
        params.append(category_code)
    where = "WHERE " + " AND ".join(filters) if filters else ""
    with _read_database(_database_path(database)) as connection:
        _require_search_indexes(connection)
        rows = connection.execute(f"""
            SELECT companies.* FROM ({matches}) AS candidates JOIN companies USING (inn)
            {where} ORDER BY inn
        """, params)
        for row in rows:
            yield _company_from_row(row)


def _company_values(document: ET.Element, skipped: Counter) -> tuple | None:
    legal = document.find("ОргВклМСП")
    person = document.find("ИПВклМСП")
    if (legal is None) == (person is None):
        skipped["missing_or_ambiguous_subject"] += 1
        return None
    if legal is not None:
        kind, inn, length = "organization", legal.get("ИННЮЛ", ""), 10
        name, short_name, ogrn = legal.get("НаимОрг"), legal.get("НаимОргСокр"), legal.get("ОГРН")
    else:
        kind, inn, length = "entrepreneur", person.get("ИННФЛ", ""), 12
        identity = person.find("ФИОИП")
        parts = (identity.get(part) for part in ("Фамилия", "Имя", "Отчество")) if identity is not None else ()
        name = " ".join(part for part in parts if part)
        short_name, ogrn = None, person.get("ОГРНИП")
    if len(inn) != length or not INN.fullmatch(inn):
        skipped["invalid_inn"] += 1
        return None

    location = document.find("СведМН")
    region = document.find("СведМН/Регион")
    region_code = location.get("КодРегион") if location is not None else None
    region_name = region.get("Наим") if region is not None else None
    codes = document.find("СвОКВЭД")
    if codes is None:
        codes = document.find("СвОКВЭДотч")
    primary = codes.find("СвОКВЭДОсн") if codes is not None else None
    primary_okved = primary.get("КодОКВЭД") if primary is not None else None
    extras = codes.findall("СвОКВЭДДоп") if codes is not None else ()
    extra_codes = sorted({code for item in extras if (code := item.get("КодОКВЭД"))})
    return (inn, kind, name or None, short_name, ogrn, region_code, region_name, primary_okved,
            json.dumps(extra_codes, separators=(",", ":")) if extra_codes else None, document.get("КатСубМСП"))


def _read_documents(stream, member: str) -> Iterator[ET.Element]:
    events = ET.iterparse(stream, events=("start", "end"))
    _, root = next(events)
    if root.tag != "Файл":
        raise ValueError(f"{member}: ожидался корневой элемент Файл")
    declared = int(root.get("КолДок", "-1"))
    count = 0
    for event, element in events:
        if event == "end" and element.tag == "Документ":
            count += 1
            yield element
            root.remove(element)
    if count != declared:
        raise ValueError(f"{member}: КолДок={declared}, прочитано {count}")


def _insert_batch(connection: sqlite3.Connection, rows: list[tuple]) -> int:
    before = connection.total_changes
    connection.executemany(INSERT_COMPANY, rows)
    saved = connection.total_changes - before
    rows.clear()
    return saved


def _fill_database(archive: ZipFile, connection: sqlite3.Connection, version: date) -> dict:
    members = [item for item in archive.infolist() if not item.is_dir() and item.filename.lower().endswith(".xml")]
    if not members:
        raise ValueError("В архиве отсутствуют XML-части реестра")
    report = {"xml_files": len(members), "read": 0, "saved": 0}
    skipped = Counter()
    rows = []
    source_date = version.strftime("%d.%m.%Y")
    for file_number, item in enumerate(members, 1):
        with archive.open(item) as stream:
            for document in _read_documents(stream, item.filename):
                report["read"] += 1
                document_date = document.get("ДатаСост")
                if document_date != source_date:
                    raise ValueError(f"{item.filename}: ожидалась дата {source_date}, получено {document_date}")
                record = _company_values(document, skipped)
                if record is not None:
                    rows.append(record)
                    if len(rows) == BATCH_SIZE:
                        report["saved"] += _insert_batch(connection, rows)
        if file_number % 500 == 0:
            logger.info("XML-части %s/%s, записей прочитано %s", file_number, len(members), report["read"])
    report["saved"] += _insert_batch(connection, rows)
    if not report["saved"]:
        raise ValueError("Архив не содержит ни одной записи, пригодной для поиска")
    duplicates = report["read"] - report["saved"] - sum(skipped.values())
    if duplicates:
        skipped["duplicate_inn"] = duplicates
    report["skipped"] = dict(skipped)
    report["by_kind"] = dict(connection.execute("SELECT kind, COUNT(*) FROM companies GROUP BY kind"))
    return report


def _read_report(database: Path) -> dict | None:
    if not database.exists():
        return None
    with _read_database(database) as connection:
        (report,) = connection.execute("SELECT report FROM snapshot").fetchone()
    return json.loads(report)


@contextmanager
def _lock_snapshot(destination: Path):
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.with_name(f".{destination.name}.lock")
    with lock_path.open("a") as lock:
        flock(lock, LOCK_EX)
        yield


def _build_search_indexes(connection: sqlite3.Connection) -> None:
    connection.create_function("normalize_name", 1, _normalize_name, deterministic=True)
    connection.execute("""
        CREATE TABLE company_names (
            name_key TEXT NOT NULL, inn TEXT NOT NULL, PRIMARY KEY (name_key, inn)
        ) WITHOUT ROWID
    """)
    connection.execute("""
        CREATE TABLE company_activities (
            code TEXT NOT NULL, inn TEXT NOT NULL, PRIMARY KEY (code, inn)
        ) WITHOUT ROWID
    """)
    logger.info("Индексируем полные и сокращённые названия")
    connection.execute("""
        INSERT OR IGNORE INTO company_names
        SELECT normalize_name(name), inn FROM companies WHERE name IS NOT NULL
        UNION ALL
        SELECT normalize_name(short_name), inn FROM companies WHERE short_name IS NOT NULL
        ORDER BY 1, 2
    """)
    logger.info("Индексируем основные и дополнительные ОКВЭД")
    connection.execute("""
        INSERT OR IGNORE INTO company_activities
        SELECT primary_okved, inn FROM companies WHERE primary_okved IS NOT NULL
        UNION ALL
        SELECT activity.value, companies.inn FROM companies, json_each(companies.additional_okved) AS activity
        ORDER BY 1, 2
    """)
    connection.execute(f"PRAGMA user_version = {SEARCH_SCHEMA_VERSION}")


def index_search(*, database: str | Path | None = None) -> bool:
    """Добавить индексы к существующему снимку и заменить его после успешной сборки."""
    destination = _database_path(database)
    with _lock_snapshot(destination):
        with TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as temp:
            staging = Path(temp) / "snapshot.sqlite3"
            with closing(sqlite3.connect(staging)) as connection:
                with _read_database(destination) as source:
                    if _has_search_indexes(source):
                        return False
                    source.backup(connection)
                connection.execute("PRAGMA cache_size = -131072")
                _build_search_indexes(connection)
                connection.commit()
            os.replace(staging, destination)
    return True


def import_snapshot(
    archive: str | Path,
    *,
    database: str | Path | None = None,
    version: date | None = None,
    expected_sha256: str | None = None,
) -> dict:
    """Опубликовать снимок целиком после проверки всех XML-частей архива."""
    archive_path = Path(archive)
    if version is None:
        match = ARCHIVE_NAME.fullmatch(archive_path.name)
        if not match:
            raise ValueError("Не удалось определить дату по имени архива. Укажите --version")
        version = datetime.strptime(match[1], "%d%m%Y").date()
    destination = _database_path(database)
    with _lock_snapshot(destination), archive_path.open("rb") as source:
        current = _read_report(destination)
        if current and current["version"] > version.isoformat():
            raise ValueError(f"Уже опубликован более свежий снимок от {current['version']}")
        checksum = hashlib.file_digest(source, "sha256").hexdigest()
        if expected_sha256 is not None and checksum != expected_sha256.lower():
            raise ValueError(f"SHA-256 архива не совпадает с ожидаемым: {checksum}")
        if current and (current["version"], current["sha256"]) == (version.isoformat(), checksum):
            return {**current, "status": "already_loaded"}

        with TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as temp:
            staging = Path(temp) / "snapshot.sqlite3"
            source.seek(0)
            with ZipFile(source) as bundle, closing(sqlite3.connect(staging)) as connection:
                connection.execute("PRAGMA cache_size = -131072")
                connection.executescript(SCHEMA)
                report = _fill_database(bundle, connection, version)
                _build_search_indexes(connection)
                report.update(version=version.isoformat(), archive=archive_path.name, sha256=checksum,
                              imported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                connection.execute("INSERT INTO snapshot VALUES (?)", (json.dumps(report),))
                connection.commit()
            os.replace(staging, destination)
    return {**report, "status": "loaded"}


def import_companies(database: str | Path | None = None) -> dict:
    """Передать проверенный SQLite-снимок в существующий репозиторий PostgreSQL."""
    from backend.repositories.registry import import_companies as store_companies
    from shared.contracts import Company as RegistryCompany

    with _read_database(_database_path(database)) as connection:
        row = connection.execute("SELECT report FROM snapshot").fetchone()
        if row is None:
            raise ValueError("В SQLite отсутствует отчёт о полном импорте реестра")
        report = json.loads(row[0])
        as_of = date.fromisoformat(report["version"])

        def records():
            for entry in connection.execute("SELECT * FROM companies ORDER BY inn"):
                company = _company_from_row(entry)
                organization = company.kind == "organization"
                yield RegistryCompany(
                    inn=company.inn, name=company.short_name or company.name,
                    full_name=company.name, short_name=company.short_name,
                    ogrn=company.ogrn if organization else None, ogrnip=None if organization else company.ogrn,
                    region=company.region_name or company.region_code, main_okved=company.primary_okved,
                    additional_okveds=list(company.additional_okved), category=company.category_code, as_of=as_of,
                )

        return store_companies(records(), snapshot=report)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Путь к локальному SQLite-снимку")
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("import", help="Загрузить ZIP-архив ФНС")
    load.add_argument("archive", type=Path)
    load.add_argument("--version", type=date.fromisoformat, help="Дата снимка в формате ГГГГ-ММ-ДД")
    load.add_argument("--sha256", help="Опубликованная контрольная сумма архива")
    commands.add_parser("import-companies", help="Загрузить SQLite-снимок в PostgreSQL")
    lookup = commands.add_parser("lookup", help="Найти запись по ИНН")
    lookup.add_argument("inn")
    commands.add_parser("index-search", help="Добавить поисковые индексы к существующему снимку")
    by_name = commands.add_parser("find-name", help="Найти кандидатов по названию")
    by_name.add_argument("name")
    by_okved = commands.add_parser("find-okved", help="Выбрать компании по ОКВЭД")
    by_okved.add_argument("code")
    by_okved.add_argument("--descendants", action="store_true", help="Включить подчинённые коды")
    by_okved.add_argument("--region", help="Код региона в реестре МСП")
    by_okved.add_argument("--category", help="Код категории МСП")
    by_okved.add_argument("--limit", type=int, default=20, help="Число записей для вывода")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.command == "import":
        output = import_snapshot(args.archive, database=args.db, version=args.version, expected_sha256=args.sha256)
    elif args.command == "import-companies":
        output = import_companies(args.db)
    elif args.command == "lookup":
        company = lookup_company(args.inn, database=args.db)
        output = asdict(company) if company is not None else None
    elif args.command == "index-search":
        output = {"status": "indexed" if index_search(database=args.db) else "already_indexed"}
    elif args.command == "find-name":
        output = [asdict(company) for company in find_companies_by_name(args.name, database=args.db)]
    else:
        if args.limit < 1:
            by_okved.error("--limit должен быть положительным")
        companies = find_companies_by_okved(args.code, include_descendants=args.descendants,
                                          region_code=args.region, category_code=args.category, database=args.db)
        with closing(companies):
            output = [asdict(company) for company in islice(companies, args.limit)]
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
