import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from backend.demo_dataset import load_archive
from backend.repositories.demo_observations import select_observations, observation_options
from datetime import date


class DemoArchiveTest(unittest.TestCase):
    def test_observation_filters(self):
        source = {'name': 'Источник', 'url': 'https://example.test/'}
        document = {'document_id': 'v1', 'source': source,
                    'text': 'Вакансия: Инженер\nРаботодатель: ООО Пример\nИНН работодателя: 6163219921\nРегион: Москва\nДата публикации: 2026-12-01'}
        rows = [{'kind': 'vacancy', 'payload': {'document': document}}]
        self.assertEqual(observation_options(rows)['event_types'], ['vacancy_published'])
        self.assertEqual(len(select_observations(rows, search='6163219921', region='Москва')), 1)
        self.assertEqual(select_observations(rows, product='Кредит'), [])
        self.assertEqual(select_observations(rows, date_from=date(2026, 12, 2)), [])
        self.assertEqual(select_observations(rows, event_type='production_launch'), [])

    def test_archive_validation(self):
        source = {'name': 'Источник', 'url': 'https://example.test/'}
        doc = {'document_id': 'news-1', 'source': source, 'text': 'Исходный текст'}
        result = {'document_id': 'news-1', 'source': source, 'status': 'no_events',
                  'events': [], 'diagnostics': []}
        files = {
            'companies.jsonl': {'inn': '6163219921', 'name': 'Компания', 'as_of': '2026-12-04'},
            'tender-record.json': {'source': source['name'], 'source_url': source['url'],
                                   'source_record_id': 'tender-1', 'text': 'Протокол'},
            'tender-candidate.json': {'status': 'verified', 'reason': 'Проверен', 'event_key': 'tender-1',
                                      'event_type': 'construction_tender_won', 'inn': '6163219921',
                                      'company_name': 'Компания', 'description': 'Протокол', 'evidence': 'Протокол'},
            'news.raw.jsonl': doc, 'news-events.demo.jsonl': result,
            'vacancies.raw.jsonl': {**doc, 'document_id': 'vacancy-1'},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'demo.zip'
            def write_archive():
                with ZipFile(path, 'w') as archive:
                    for name, data in files.items():
                        archive.writestr('factscope-demo/' + name, json.dumps(data))
            write_archive()
            companies, tender, candidate, materials = load_archive(path)
            self.assertEqual(companies[0].inn, candidate.inn)
            self.assertEqual(tender.source_record_id, 'tender-1')
            self.assertEqual([m[0] for m in materials], ['news', 'vacancy'])
            result['document_id'] = 'wrong-id'
            write_archive()
            with self.assertRaises(ValueError):
                load_archive(path)
