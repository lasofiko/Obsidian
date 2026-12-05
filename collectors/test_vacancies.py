import unittest
from unittest.mock import MagicMock

import requests

from collectors.vacancies import collect_vacancies, compare_snapshots, vacancy_document

INN = "3663125835"


def job(key, inn=INN):
    return {"vacancy": {"id": key, "job-name": "Инженер", "company": {"name": "ООО Пример", "inn": inn},
                         "contact_list": [{"contact_value": "excluded@example.org"}]}}


class VacanciesTest(unittest.TestCase):
    def test_retries_a_transient_timeout_without_skipping_the_page(self):
        session = MagicMock()
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = {"status": "200", "results": {"vacancies": [job("one")]}}
        session.get.side_effect = [requests.ReadTimeout("временно"), response]
        documents = list(collect_vacancies(session, limit=1))
        self.assertEqual([document.document_id for document in documents], ["trudvsem:vacancy:one"])
        self.assertEqual(session.get.call_args_list[0], session.get.call_args_list[1])

    def test_returns_stable_id_and_omits_contact_fields(self):
        doc = vacancy_document(job("01"))
        self.assertEqual(doc.document_id, "trudvsem:vacancy:01")
        self.assertIn(INN, doc.text)
        self.assertNotIn("excluded@example.org", doc.text)

    def test_rejects_mixed_employer_results_for_snapshot(self):
        def response(*_):
            return {"status": "200", "results": {"vacancies": [job("one", "7700000009")]}}
        with self.assertRaisesRegex(OSError, "ИНН работодателя"):
            list(collect_vacancies(None, inn=INN, get_json=response))

    def test_measures_change_in_distinct_active_postings(self):
        before = {"inn": INN, "date": "2026-12-03", "vacancy_ids": ["one", "two", "two"]}
        after = {"inn": INN, "date": "2026-12-04", "vacancy_ids": ["one", "three", "four"]}
        change = compare_snapshots(before, after)
        self.assertEqual((change["active_before"], change["active_after"], change["change"]), (2, 3, 1))
        with self.assertRaises(ValueError):
            compare_snapshots(after, after)
