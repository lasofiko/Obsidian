"""Ручная проверка сведений ФНС по ИНН юрлица."""
import argparse
import json
import re
import time
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

import requests
from urllib3.exceptions import HTTPError

GIR_BO = "https://bo.nalog.gov.ru"
EGRUL = "https://egrul.nalog.ru"
MAX_REPLY = 3_000_000
MAX_PDF = 25_000_000
MAX_XML = 128 * 1024**2
MAX_ARCHIVE_XML = 3 * 1024**3


class ProbeError(Exception):
    pass


class PlainXML:
    """Reject DTDs before the streaming parser can expand internal entities."""

    def __init__(self, stream):
        self.stream = stream
        self.tail = b""

    def read(self, size):
        chunk = self.stream.read(size)
        markup = self.tail + chunk.replace(b"\0", b"").upper()
        if b"<!DOCTYPE" in markup:
            raise ProbeError("XML с DTD не поддерживается")
        self.tail = markup[-8:]
        return chunk


def private_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class PublicFNS:
    """A same-origin, bounded session for a single manual probe."""

    def __init__(self, base, *, budget=45):
        if base not in {GIR_BO, EGRUL}:
            raise ProbeError("Адрес вне официальных источников ФНС")
        self.base = base
        self.deadline = time.monotonic() + budget
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Accept-Encoding": "identity", "User-Agent": "FactScope-FNS-Probe/1.0"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.session.close()

    def get_bytes(self, path, *, params=None, form=None, limit=MAX_REPLY):
        # Paths are constants or contain quoted IDs from these same official endpoints.
        if not path.startswith("/") or path.startswith("//"):
            raise ProbeError("Неверный путь публичного источника")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProbeError("Истёк лимит времени проверки источника")
        try:
            with self.session.request("POST" if form is not None else "GET", self.base + path, params=params,
                                      data=form, timeout=(min(4, remaining), min(8, remaining)),
                                      allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise ProbeError(f"Источник ответил HTTP {response.status_code}")
                body = bytearray()
                while chunk := response.raw.read1(8192, decode_content=True):
                    if time.monotonic() > self.deadline or len(body) + len(chunk) > limit:
                        raise ProbeError("Превышен лимит времени или размера ответа")
                    body.extend(chunk)
                return bytes(body)
        except (requests.RequestException, HTTPError, OSError) as exc:
            raise ProbeError("Публичный источник недоступен") from exc

    def get_json(self, path, *, expected=dict, params=None, form=None):
        try:
            data = json.loads(self.get_bytes(path, params=params, form=form))
        except ValueError as exc:
            raise ProbeError("Источник не вернул JSON") from exc
        if not isinstance(data, expected):
            raise ProbeError("Неожиданный формат ответа источника")
        return data


def save_pdf(path, payload):
    if not payload.startswith(b"%PDF-"):
        raise ProbeError("Источник не вернул PDF")
    path.write_bytes(payload)


def object_rows(value):
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProbeError("Неожиданный формат списка записей источника")
    return value


def numeric_amount(value):
    raw = str(value)
    if len(raw) > 64:
        raise ProbeError("В отчёте неожиданное значение показателя")
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise ProbeError("В отчёте неожиданное значение показателя") from exc
    if not amount.is_finite():
        raise ProbeError("В отчёте неожиданное значение показателя")
    return amount


def download_gir_bo(client, inn, output):
    result = client.get_json("/advanced-search/organizations/search", params={"query": inn, "page": 0, "size": 20})
    companies = [item for item in object_rows(result.get("content", []))
                 if isinstance(item.get("inn"), str) and re.sub(r"<[^>]+>", "", item["inn"]) == inn]
    if len(companies) != 1:
        raise ProbeError("Однозначная карточка по ИНН не найдена")
    org = int(companies[0]["id"])
    reports = client.get_json(f"/nbo/organizations/{org}/bfo/", expected=list)
    annual = [(int(report["period"]), item["correction"]) for report in object_rows(reports)
              for item in object_rows(report.get("typeCorrections", []))
              if item.get("type") == 12 and isinstance(item.get("correction"), dict) and item["correction"]]
    if not annual:
        raise ProbeError("Годовая отчётность не найдена")
    year, revision = max(annual, key=lambda report: (report[0], int(report[1].get("correctionVersion") or 0)))
    path = f"/download/bfo/pdf/{org}"
    params = {"period": year, "detailId": int(revision["id"])}
    save_pdf(output / f"gir-bo-{year}.pdf", client.get_bytes(path, params=params, limit=MAX_PDF))
    private_json(output / "gir-bo.json", reports)
    # Keep the published value and code. Mapping units into comparable amounts belongs to ingestion.
    fields = revision.get("financialResult") or {}
    if not isinstance(fields, dict):
        raise ProbeError("Неожиданный формат финансовой отчётности")
    amounts = {}
    for code in ("current2110", "current2400"):
        if fields.get(code) is not None:
            amounts[code] = str(numeric_amount(fields[code]))
    return {"inn": inn, "company": companies[0].get("shortName"), "year": year,
            "source_url": f"{GIR_BO}/organizations-card/{org}", "reported_fields": amounts}


def check_captcha(data):
    if any(data.get(field) for field in ("captchaRequired", "captchaSearch", "captchaVyp")):
        raise ProbeError("ЕГРЮЛ запросил CAPTCHA. Откройте выписку в браузере.")


def wait_egrul(client, path):
    for attempt in range(10):
        if attempt:
            time.sleep(1)
        result = client.get_json(path)
        check_captcha(result)
        if result.get("status") == "error":
            raise ProbeError("ЕГРЮЛ сообщил об ошибке формирования результата")
        if result.get("status") == "ready" or "rows" in result:
            return result
    raise ProbeError("ЕГРЮЛ ещё формирует результат")


def download_egrul(client, inn, output):
    page = client.get_bytes("/index.html").decode("utf-8", errors="replace")
    if re.search(r"CAPTCHA_REQUIRED\s*=\s*true", page, flags=re.I):
        raise ProbeError("ЕГРЮЛ запросил CAPTCHA. Откройте выписку в браузере.")
    if "frmSearch" not in page:
        raise ProbeError("Публичная форма ЕГРЮЛ не найдена")
    client.session.headers.update({"Referer": EGRUL + "/index.html", "X-Requested-With": "XMLHttpRequest"})
    found = client.get_json("/", form={"query": inn, "region": "", "page": ""})
    check_captcha(found)
    response = wait_egrul(client, "/search-result/" + quote(found["t"], safe=""))
    companies = [item for item in object_rows(response.get("rows")) if item.get("i") == inn]
    if len(companies) != 1:
        raise ProbeError("Однозначная запись ЕГРЮЛ по ИНН не найдена")
    company = companies[0]
    token = quote(company["t"], safe="")
    check_captcha(client.get_json("/vyp-request/" + token, params={"r": ""}))
    wait_egrul(client, "/vyp-status/" + token)
    save_pdf(output / "egrul.pdf", client.get_bytes("/vyp-download/" + token, limit=MAX_PDF))
    return {"company": company.get("n"), "inn": inn, "ogrn": company.get("o"), "source_url": EGRUL + "/index.html"}


def find_financial_totals(inn, archive, year):
    matches = []
    with ZipFile(archive) as source:
        entries = [item for item in source.infolist() if item.filename.lower().endswith(".xml")]
        if not entries or any(item.file_size > MAX_XML for item in entries) or sum(item.file_size for item in entries) > MAX_ARCHIVE_XML:
            raise ProbeError("В ZIP нет XML или превышен лимит XML")
        for entry in entries:
            with source.open(entry) as document:
                records = ET.iterparse(PlainXML(document), events=("start", "end"))
                _, root = next(records)
                for event, record in records:
                    if event != "end" or record.tag != "Документ":
                        continue
                    company = record.find("СведНП")
                    if company is not None and company.get("ИННЮЛ") == inn:
                        totals = record.find("СведДохРасх")
                        if totals is None:
                            raise ProbeError("В записи по ИНН нет сумм доходов и расходов")
                        for attribute in ("СумДоход", "СумРасход"):
                            numeric_amount(totals.get(attribute))
                        matches.append({"company": company.get("НаимОрг"), "inn": inn, "archive_year": year,
                                        "income_rub": totals.attrib["СумДоход"], "expense_rub": totals.attrib["СумРасход"],
                                        "publication_date": record.get("ДатаДок"), "archive_file": archive.name,
                                        "member": entry.filename})
                        if len(matches) > 1:
                            raise ProbeError("В ZIP больше одной записи по ИНН. Проверьте выгрузку вручную.")
                    root.clear()
    if not matches:
        raise ProbeError("ИНН отсутствует в выгрузке ФНС")
    return matches[0]


def run_online(base, check, inn, output):
    with PublicFNS(base) as client:
        return check(client, inn, output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inn", help="10-значный ИНН юридического лица")
    parser.add_argument("--online", action="store_true", help="Проверить официальные сайты ГИР БО и ЕГРЮЛ")
    parser.add_argument("--archive", type=Path, help="Уже скачанный ZIP ФНС «Доходы и расходы»")
    parser.add_argument("--archive-year", type=int, help="Отчётный год указанной выгрузки")
    parser.add_argument("--data-dir", type=Path, default=Path(".cache/fns-probe"))
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9]{10}", args.inn):
        parser.error("Нужен 10-значный ИНН юридического лица")
    if not args.online and not args.archive:
        parser.error("Выберите --online или укажите локальный --archive")
    if bool(args.archive) != bool(args.archive_year) or args.archive_year and not 2000 <= args.archive_year <= 2100:
        parser.error("--archive и корректный --archive-year указываются вместе")

    args.data_dir.mkdir(parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix=f"{args.inn}-", dir=args.data_dir.resolve()))
    checks = {}
    if args.online:
        checks["gir-bo"] = lambda: run_online(GIR_BO, download_gir_bo, args.inn, output)
        checks["egrul"] = lambda: run_online(EGRUL, download_egrul, args.inn, output)
    if args.archive:
        checks["fns-zip"] = lambda: find_financial_totals(args.inn, args.archive, args.archive_year)
    summary = {}
    for label, check in checks.items():
        try:
            summary[label] = {"status": "ok", **check()}
        except ProbeError as exc:
            summary[label] = {"status": "error", "reason": str(exc)}
        except (OSError, BadZipFile, ET.ParseError, KeyError, ValueError, TypeError, ArithmeticError, StopIteration):
            summary[label] = {"status": "error", "reason": "Ошибка чтения или неизвестный формат источника"}
        print(f"{label} · {summary[label]['status']}", flush=True)
    private_json(output / "summary.json", summary)
    print(f"Результаты · {output / 'summary.json'}")
    return int(any(item["status"] == "error" for item in summary.values()))


if __name__ == "__main__":
    raise SystemExit(main())
