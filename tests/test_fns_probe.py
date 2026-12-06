import json
from zipfile import ZipFile

import pytest

from collectors import fns_probe

INN = "6163219921"
XML = f"""<Файл><Документ ДатаДок="25.11.2026">
<СведНП ИННЮЛ="{INN}" НаимОрг="Тестовая компания"/>
<СведДохРасх СумДоход="1234" СумРасход="567"/>
</Документ></Файл>"""


def archive(tmp_path, *, duplicate=False):
    path = tmp_path / "source.zip"
    with ZipFile(path, "w") as zipped:
        zipped.writestr("source.xml", XML)
        if duplicate:
            zipped.writestr("duplicate.xml", XML)
    return path


def test_offline_cli_uses_explicit_year_and_never_opens_network(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Локальная проверка не обращается к сети")

    monkeypatch.setattr(fns_probe, "run_online", unexpected)
    output = tmp_path / "results"
    assert fns_probe.main([INN, "--archive", str(archive(tmp_path)), "--archive-year", "2025",
                           "--data-dir", str(output)]) == 0
    report, = output.glob("*/summary.json")
    data = json.loads(report.read_bytes())["fns-zip"]
    assert data["archive_year"] == 2025 and data["income_rub"] == "1234" and data["expense_rub"] == "567"
    assert data["member"] == "source.xml" and "revenue_rub" not in data


def test_zip_rejects_ambiguous_company_and_oversize(tmp_path, monkeypatch):
    zipped = archive(tmp_path, duplicate=True)
    with pytest.raises(fns_probe.ProbeError, match="больше одной записи"):
        fns_probe.find_financial_totals(INN, zipped, 2025)
    monkeypatch.setattr(fns_probe, "MAX_XML", 10)
    with pytest.raises(fns_probe.ProbeError, match="лимит"):
        fns_probe.find_financial_totals(INN, zipped, 2025)


def test_archive_rejects_dtd_before_xml_parsing(tmp_path):
    source = tmp_path / "source.zip"
    with ZipFile(source, "w") as archive_file:
        archive_file.writestr("source.xml", ('<!DOCTYPE Файл []>' + XML).encode("utf-16"))
    with pytest.raises(fns_probe.ProbeError, match="DTD"):
        fns_probe.find_financial_totals(INN, source, 2025)


def test_egrul_stops_on_captcha(tmp_path):
    class Source:
        def get_bytes(self, path):
            assert path == "/index.html"
            return b"<html>CAPTCHA_REQUIRED = true</html>"

    with pytest.raises(fns_probe.ProbeError, match="CAPTCHA"):
        fns_probe.download_egrul(Source(), INN, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_gir_bo_matches_exact_inn_and_selects_latest_correction(tmp_path):
    class Source:
        def get_json(self, path, **kwargs):
            if path.endswith("/search"):
                assert kwargs["params"]["query"] == INN
                return {"content": [{"inn": "1612219921", "id": 1}, {"inn": f"<em>{INN}</em>", "id": 2}]}
            assert path == "/nbo/organizations/2/bfo/"
            return [{"period": "2025", "typeCorrections": [
                {"type": 12, "correction": {"id": 20, "correctionVersion": 0}},
                {"type": 12, "correction": {"id": 21, "correctionVersion": 1,
                                             "financialResult": {"current2110": 42}}},
            ]}]

        def get_bytes(self, path, **kwargs):
            assert path == "/download/bfo/pdf/2" and kwargs["params"]["detailId"] == 21
            return b"%PDF-1.6\n"

    assert fns_probe.download_gir_bo(Source(), INN, tmp_path)["reported_fields"] == {"current2110": "42"}
    assert (tmp_path / "gir-bo-2025.pdf").read_bytes().startswith(b"%PDF-")
