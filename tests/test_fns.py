import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from collectors.fns import (
    find_companies_by_name,
    find_companies_by_okved,
    import_snapshot,
    index_search,
    lookup_company,
)


ORGANIZATION = (
    '<ОргВклМСП ИННЮЛ="0123456789" НаимОрг="Тестовая компания"/>'
    '<СведМН КодРегион="01"><Регион Наим="Тестовый регион"/></СведМН>'
    '<СвОКВЭД><СвОКВЭДОсн КодОКВЭД="43.21"/>'
    '<СвОКВЭДДоп КодОКВЭД="43.22"/></СвОКВЭД>'
)
ENTREPRENEUR = (
    '<ИПВклМСП ИННФЛ="012345678901"><ФИОИП Фамилия="Тестов" Имя="Иван"/></ИПВклМСП>'
)


def write_archive(path, version, records, *, declared=None):
    count = len(records) if declared is None else declared
    contents = "".join(
        f'<Документ ДатаСост="{version:%d.%m.%Y}" КатСубМСП="2">{record}</Документ>'
        for record in records
    )
    xml = f'<?xml version="1.0" encoding="windows-1251"?><Файл КолДок="{count}">{contents}</Файл>'
    with ZipFile(path, "w") as archive:
        archive.writestr("part-01.xml", xml.encode("cp1251", errors="xmlcharrefreplace"))


class RegistryImportTest(unittest.TestCase):
    def setUp(self):
        workdir = Path(self.enterContext(TemporaryDirectory()))
        self.database = workdir / "registry.sqlite3"
        self.archive = workdir / "data-10112026-structure-12052026.zip"
        self.version = date(2026, 11, 10)

    def test_import_counts_and_reuses_identical_version(self):
        write_archive(self.archive, self.version, [ORGANIZATION, ENTREPRENEUR, ORGANIZATION])
        result = import_snapshot(self.archive, database=self.database)
        self.assertEqual(result["status"], "loaded")
        self.assertEqual((result["read"], result["saved"]), (3, 2))
        self.assertEqual(result["skipped"], {"duplicate_inn": 1})
        self.assertEqual(result["by_kind"], {"organization": 1, "entrepreneur": 1})
        company = lookup_company("0123456789", database=self.database)
        self.assertEqual((company.region_code, company.primary_okved, company.additional_okved),
                         ("01", "43.21", ("43.22",)))
        self.assertEqual(lookup_company("012345678901", database=self.database).name, "Тестов Иван")
        self.assertIsNone(lookup_company("0000000000", database=self.database))
        replay = import_snapshot(self.archive, database=self.database)
        self.assertEqual(replay, {**result, "status": "already_loaded"})

    def test_incomplete_update_leaves_last_complete_snapshot_available(self):
        write_archive(self.archive, self.version, [ORGANIZATION])
        import_snapshot(self.archive, database=self.database)
        previous = self.database.read_bytes()

        new_archive = self.archive.with_name("data-10122026-structure-12052026.zip")
        write_archive(new_archive, date(2026, 12, 10), [ENTREPRENEUR], declared=2)
        with self.assertRaisesRegex(ValueError, "КолДок=2"):
            import_snapshot(new_archive, database=self.database)

        self.assertEqual(self.database.read_bytes(), previous)
        self.assertIsNotNone(lookup_company("0123456789", database=self.database))
        self.assertIsNone(lookup_company("012345678901", database=self.database))

    def test_name_search_returns_all_candidates_and_preserves_identity_fields(self):
        first = (
            '<ОргВклМСП ИННЮЛ="0800002254" ОГРН="1220800000266" '
            'НаимОрг="Общество с ограниченной ответственностью «РЕГИОН‑ЮГ»" '
            'НаимОргСокр="ООО РЕГИОН-ЮГ"/><СведМН КодРегион="08"/>'
        )
        second = (
            '<ОргВклМСП ИННЮЛ="6163219921" ОГРН="1206100019366" '
            'НаимОрг="ООО Регион - Юг"/><СведМН КодРегион="61"/>'
        )
        write_archive(self.archive, self.version, [first, second, ENTREPRENEUR])
        import_snapshot(self.archive, database=self.database)

        found = find_companies_by_name('ооо "регион–юг"', database=self.database)
        self.assertEqual([(c.inn, c.region_code, c.ogrn) for c in found], [
            ("0800002254", "08", "1220800000266"),
            ("6163219921", "61", "1206100019366"),
        ])
        self.assertEqual(find_companies_by_name("ИП Тестов Иван", database=self.database)[0].kind, "entrepreneur")
        self.assertEqual(find_companies_by_name("Отсутствует", database=self.database), [])

    def test_okved_search_uses_both_fields_and_excludes_neighbouring_branches(self):
        primary_and_additional = ORGANIZATION.replace('КодОКВЭД="43.22"', 'КодОКВЭД="43.21"')
        additional_only = ENTREPRENEUR + (
            '<СведМН КодРегион="02"/><СвОКВЭД><СвОКВЭДОсн КодОКВЭД="62.01"/>'
            '<СвОКВЭДДоп КодОКВЭД="43.21"/><СвОКВЭДДоп КодОКВЭД="43.22"/></СвОКВЭД>'
        )
        neighbour = ORGANIZATION.replace('ИННЮЛ="0123456789"', 'ИННЮЛ="0123456790"').replace('43.2', '43.3')
        write_archive(self.archive, self.version, [primary_and_additional, additional_only, neighbour])
        import_snapshot(self.archive, database=self.database)

        def find(code, **filters):
            return [company.inn for company in find_companies_by_okved(code, database=self.database, **filters)]

        self.assertEqual(find("43.21"), ["0123456789", "012345678901"])
        self.assertEqual(find("43.2"), [])
        self.assertEqual(find("43.2", include_descendants=True), ["0123456789", "012345678901"])
        self.assertEqual(find("43.21", region_code="02", category_code="2"), ["012345678901"])
        self.assertEqual(find("43.21", category_code="1"), [])

    def test_indexes_can_be_added_to_existing_snapshot_without_reimport(self):
        write_archive(self.archive, self.version, [ORGANIZATION])
        with patch("collectors.fns._build_search_indexes"):
            import_snapshot(self.archive, database=self.database)
        self.assertIsNotNone(lookup_company("0123456789", database=self.database))
        with self.assertRaisesRegex(RuntimeError, "index-search"):
            find_companies_by_name("Тестовая компания", database=self.database)

        self.assertTrue(index_search(database=self.database))
        self.assertFalse(index_search(database=self.database))
        self.assertEqual(find_companies_by_name("Тестовая компания", database=self.database)[0].inn, "0123456789")
        self.assertEqual(import_snapshot(self.archive, database=self.database)["status"], "already_loaded")
