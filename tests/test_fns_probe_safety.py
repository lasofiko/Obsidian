"""Offline regression tests for the manually invoked FNS probe."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from collectors import fns_probe

INN = "6163219921"


class FnsProbeSafetyTests(unittest.TestCase):
    def test_invalid_export_amount_is_not_accepted_as_rubles(self):
        with TemporaryDirectory() as directory:
            archive = Path(directory) / "export.zip"
            with ZipFile(archive, "w") as source:
                source.writestr("test.xml", f'<Файл><Документ><СведНП ИННЮЛ="{INN}"/>'
                                '<СведДохРасх СумДоход="NaN" СумРасход="42"/></Документ></Файл>')
            with self.assertRaises(fns_probe.ProbeError):
                fns_probe.find_financial_totals(INN, archive, 2025)

    def test_malformed_gir_bo_response_is_reported_as_source_error(self):
        class Source:
            def get_json(self, *args, **kwargs):
                return {"content": [None]}

        with TemporaryDirectory() as directory, self.assertRaises(fns_probe.ProbeError):
            fns_probe.download_gir_bo(Source(), INN, Path(directory))

    def test_malformed_source_does_not_block_independent_archive(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            source = path / "export.zip"
            with ZipFile(source, "w") as archive:
                archive.writestr("test.xml", f'<Файл><Документ><СведНП ИННЮЛ="{INN}"/>'
                                 '<СведДохРасх СумДоход="1234" СумРасход="42"/></Документ></Файл>')
            with patch.object(fns_probe, "run_online", side_effect=fns_probe.ProbeError("Недоступен")):
                status = fns_probe.main([INN, "--online", "--archive", str(source), "--archive-year", "2025",
                                         "--data-dir", str(path / "results")])
            self.assertEqual(status, 1)
            import json
            data = json.loads(next((path / "results").glob("*/summary.json")).read_text())
            self.assertEqual(data["fns-zip"]["status"], "ok")
            self.assertEqual(data["gir-bo"]["status"], "error")
