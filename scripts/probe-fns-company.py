"""Проверяет получение отчётности, выписки и строки открытой выгрузки ФНС по ИНН."""

import argparse
import fcntl
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import quote, urlencode
from zipfile import BadZipFile, ZipFile, is_zipfile


GIR_BO = "https://bo.nalog.gov.ru"
EGRUL = "https://egrul.nalog.ru/"
ARCHIVE_YEAR = 2025
ARCHIVE_FILE = "data-20261125-structure-20180110.zip"
ARCHIVE_URL = "https://file.nalog.ru/opendata/7707329152-revexp/" + ARCHIVE_FILE


class ProbeError(Exception):
    pass


def curl(url, *, timeout=20, options=()):
    request = ["/usr/bin/curl", "--disable", "--silent", "--show-error", "--fail", "--location",
               "--max-redirs", "4", "--proto", "=https", "--proto-redir", "=https",
               "--connect-timeout", "8", "--max-time", str(timeout)]
    result = subprocess.run([*request, *options, url], capture_output=True, check=False)
    if result.returncode:
        raise ProbeError(result.stderr.decode(errors="replace").strip() or f"curl завершился с кодом {result.returncode}")
    return result.stdout


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(payload, expected=dict):
    try:
        value = json.loads(payload)
    except ValueError as exc:
        raise ProbeError("Сайт не вернул JSON") from exc
    if not isinstance(value, expected):
        raise ProbeError("Сайт вернул JSON в неожиданном формате")
    return value


def save_pdf(path, payload):
    if not payload.startswith(b"%PDF-"):
        raise ProbeError("Сайт не вернул PDF")
    path.write_bytes(payload)


def download_gir_bo(inn, output):
    query = urlencode({"query": inn, "page": 0, "size": 20})
    search_url = f"{GIR_BO}/advanced-search/organizations/search?{query}"
    entries = read_json(curl(search_url)).get("content", [])
    company = next((entry for entry in entries if re.sub(r"<[^>]+>", "", entry.get("inn") or "") == inn), None)
    if company is None:
        raise ProbeError("Компания по ИНН не найдена")
    org_id = int(company["id"])
    reports = read_json(curl(f"{GIR_BO}/nbo/organizations/{org_id}/bfo/"), list)
    annual = [
        (int(report["period"]), item["correction"])
        for report in reports for item in report.get("typeCorrections", [])
        if item.get("type") == 12 and item.get("correction")
    ]
    if not annual:
        raise ProbeError("Опубликованная годовая отчётность не найдена")
    year, revision = max(annual, key=lambda report: (report[0], report[1].get("correctionVersion") or 0))
    detail_id = int(revision["id"])
    card_url = f"{GIR_BO}/organizations-card/{org_id}"
    pdf_url = f"{GIR_BO}/download/bfo/pdf/{org_id}?period={year}&detailId={detail_id}"
    save_pdf(output / f"gir-bo-{year}.pdf", curl(pdf_url, timeout=35, options=("--max-filesize", "25000000")))
    write_json(output / "gir-bo.json", reports)
    financials = revision.get("financialResult") or {}
    amounts = {
        field: format(Decimal(str(financials[code])) * 1000, ".2f")
        for field, code in (("revenue_rub", "current2110"), ("net_profit_rub", "current2400"))
        if financials.get(code) is not None
    }
    return {"company": company.get("shortName"), "year": year, "source_url": card_url, **amounts}


def check_captcha(data):
    if any(data.get(field) for field in ("captchaRequired", "captchaSearch", "captchaVyp")):
        raise ProbeError("ЕГРЮЛ запросил CAPTCHA. Выписку можно получить в браузере")


def wait_egrul(request, path):
    for _ in range(10):
        result = read_json(request(path))
        check_captcha(result)
        if result.get("status") == "error":
            raise ProbeError("ЕГРЮЛ сообщил об ошибке формирования результата")
        if result.get("status") == "ready" or "rows" in result:
            return result
        time.sleep(1)
    raise ProbeError("ЕГРЮЛ ещё формирует результат. Повторите попытку позже")


def download_egrul(inn, output):
    cookie_file = output / ".egrul-session"
    session = ("-b", str(cookie_file), "-c", str(cookie_file))
    try:
        page = curl(EGRUL + "index.html", options=session).decode(errors="replace")
        if "CAPTCHA_REQUIRED = true" in page:
            raise ProbeError("ЕГРЮЛ запросил CAPTCHA. Выписку можно получить в браузере")
        if "frmSearch" not in page:
            raise ProbeError("Публичная форма ЕГРЮЛ не найдена")

        def request(path, *options):
            return curl(EGRUL + path, options=(*session, "-e", EGRUL + "index.html",
                                               "-H", "X-Requested-With: XMLHttpRequest", *options))

        form = urlencode({"query": inn, "region": "", "page": "", "vyp3CaptchaToken": ""})
        search = read_json(request("", "--data", form))
        check_captcha(search)
        token = quote(search["t"], safe="")
        results = wait_egrul(request, "search-result/" + token)
        company = next((row for row in results["rows"] if row.get("i") == inn), None)
        if company is None:
            raise ProbeError("Компания по ИНН не найдена")
        token = quote(company["t"], safe="")
        check_captcha(read_json(request("vyp-request/" + token + "?r=")))
        wait_egrul(request, "vyp-status/" + token)
        save_pdf(output / "egrul.pdf", request("vyp-download/" + token, "--max-filesize", "25000000"))
    finally:
        cookie_file.unlink(missing_ok=True)
    return {"company": company.get("n"), "inn": inn, "ogrn": company.get("o"), "source_url": EGRUL + "index.html"}


def ensure_archive(data_dir):
    archive = data_dir / ARCHIVE_FILE
    with archive.with_suffix(".zip.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if is_zipfile(archive):
            print("ФНС ZIP — использую сохранённый архив", flush=True)
            return archive
        partial = archive.with_suffix(".zip.part")
        print("ФНС ZIP — скачиваю около 99 МБ. При повторном запуске загрузка продолжится", flush=True)
        options = ("--continue-at", "-", "--output", str(partial), "--max-filesize", "120000000")
        if not is_zipfile(partial):
            curl(ARCHIVE_URL, timeout=180, options=options)
        if not is_zipfile(partial):
            raise ProbeError("Полученный файл не является ZIP")
        partial.replace(archive)
        return archive


def find_financial_totals(inn, archive):
    with ZipFile(archive) as source:
        for entry in source.namelist():
            if not entry.lower().endswith(".xml"):
                continue
            with source.open(entry) as document:
                records = ET.iterparse(document, events=("start", "end"))
                _, root = next(records)
                for event, record in records:
                    if event != "end" or record.tag != "Документ":
                        continue
                    company = record.find("СведНП")
                    if company is not None and company.get("ИННЮЛ") == inn:
                        totals = record.find("СведДохРасх")
                        if totals is None:
                            raise ProbeError("В записи по ИНН нет сумм доходов и расходов")
                        return {"company": company.get("НаимОрг"), "inn": inn, "year": ARCHIVE_YEAR,
                                "income_rub": totals.attrib["СумДоход"], "expense_rub": totals.attrib["СумРасход"],
                                "publication_date": record.get("ДатаДок"), "source_url": ARCHIVE_URL}
                    root.clear()
    raise ProbeError("ИНН отсутствует в выгрузке ФНС")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inn", nargs="?", default="6163219921", help="ИНН юрлица, по умолчанию ООО «РЕГИОН-ЮГ»")
    parser.add_argument("--data-dir", type=Path, default=Path(".cache/fns-probe"), help="каталог результатов и архива")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{10}", args.inn):
        parser.error("нужен 10-значный ИНН юридического лица")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix=f"{args.inn}-", dir=args.data_dir.resolve()))
    print(f"ИНН {args.inn} · результаты в {output}", flush=True)
    summary = {}
    checks = (
        ("ГИР БО", "gir-bo", lambda: download_gir_bo(args.inn, output)),
        ("ЕГРЮЛ", "egrul", lambda: download_egrul(args.inn, output)),
        ("ФНС ZIP", "fns-zip", lambda: find_financial_totals(args.inn, ensure_archive(args.data_dir))),
    )
    for label, key, check in checks:
        try:
            summary[key] = {"status": "ok", **check()}
            if key == "fns-zip":
                write_json(output / "fns-zip-row.json", summary[key])
            print(f"{label} — получено", flush=True)
        except (ProbeError, OSError, BadZipFile, ET.ParseError, KeyError, ValueError, TypeError, InvalidOperation) as exc:
            summary[key] = {"status": "error", "reason": str(exc)}
            print(f"{label} — {exc}", flush=True)
    destination = output / "summary.json"
    write_json(destination, summary)
    print(f"Сводка — {destination}")
    return int(any(result["status"] == "error" for result in summary.values()))


if __name__ == "__main__":
    raise SystemExit(main())
