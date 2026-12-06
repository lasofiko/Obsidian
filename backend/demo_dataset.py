"""Load the supplied demo archive into a dedicated database, without calling LLM."""
import argparse
import json
from zipfile import ZipFile

from sqlalchemy import text

from backend.models.contracts import RawDocument, Candidate
from backend.processing import legacy_document, process_queue
from backend.repositories.ml_registry import PostgresRegistry
from backend.repositories.registry import engine, import_companies
from ml.extractor import extract_candidate
from ml.news_parser import NewsResult
from shared.contracts import Company, RawRecord


def load_archive(path):
    with ZipFile(path) as archive:
        def read(name):
            item = archive.getinfo('factscope-demo/' + name)
            if item.file_size > 10_000_000:
                raise ValueError('Демонстрационный файл слишком велик')
            return archive.read(item).decode('utf-8')

        def lines(name, model):
            return [model.model_validate_json(line) for line in read(name).splitlines() if line.strip()]

        companies = lines('companies.jsonl', Company)
        tender = RawRecord.model_validate_json(read('tender-record.json'))
        expected = Candidate.model_validate_json(read('tender-candidate.json'))
        news = {d.document_id: d for d in lines('news.raw.jsonl', RawDocument)}
        results = lines('news-events.demo.jsonl', NewsResult)
        vacancies = lines('vacancies.raw.jsonl', RawDocument)
    if expected.status != 'verified' or expected.inn not in {c.inn for c in companies}:
        raise ValueError('В архиве нет контрольной записи победителя')
    if {r.document_id for r in results} != set(news):
        raise ValueError('Новостные документы и результаты не совпадают')
    materials = []
    for result in results:
        doc = news[result.document_id]
        if result.source != doc.source or any(e.evidence not in doc.text for e in result.events):
            raise ValueError(f'Не подтверждена цитата или источник: {doc.document_id}')
        materials.append(('news', doc.document_id, {'document': doc.model_dump(mode='json'),
                          'result': result.model_dump(mode='json')}))
    for doc in vacancies:
        materials.append(('vacancy', doc.document_id, {'document': doc.model_dump(mode='json')}))
    return companies, tender, expected, materials


def import_demo(path):
    companies, tender, expected, materials = load_archive(path)
    with engine.connect() as conn:
        if conn.scalar(text('SELECT current_database()')) != 'factscope_demo':
            raise RuntimeError('Импорт разрешён только в отдельную БД factscope_demo')
        if conn.scalar(text('SELECT EXISTS (SELECT FROM company_registry_snapshot)')):
            raise RuntimeError('Нельзя импортировать демо в БД с полным снимком реестра')
    import_companies(companies, control_dataset=True)

    def no_model(_):
        raise ValueError('Контрольный протокол должен разбираться локально, без LLM')

    def extract(key, record):
        if record.source_record_id != tender.source_record_id or record.text != tender.text:
            raise ValueError('Посторонний документ в демонстрационной очереди')
        candidate = extract_candidate(legacy_document(record), registry=PostgresRegistry(), classify=no_model)
        if (candidate.status, candidate.event_key, candidate.inn) != (expected.status, expected.event_key, expected.inn):
            raise ValueError('Результат разбора протокола не соответствует контрольному примеру')
        return candidate

    result = process_queue(collect=lambda: [tender], extract=extract)
    if result.get('state') != 'finished':
        raise RuntimeError(f'Не удалось обработать тендер: {result}')
    with engine.begin() as conn:
        from backend.pipeline import event_id_for
        card = conn.scalar(text('SELECT payload FROM events WHERE event_id=:id'),
                           {'id': event_id_for(expected.event_key)})
        if not card or card['inn'] != expected.inn:
            raise RuntimeError('Контрольный сигнал не опубликован')
        for kind, key, payload in materials:
            conn.execute(text('''INSERT INTO demo_materials(kind,document_id,payload)
                VALUES (:kind,:key,CAST(:payload AS jsonb))
                ON CONFLICT(kind,document_id) DO UPDATE SET payload=EXCLUDED.payload'''),
                dict(kind=kind, key=key, payload=json.dumps(payload, ensure_ascii=False)))
    return {**result, 'news': sum(k == 'news' for k, _, _ in materials),
            'vacancies': sum(k == 'vacancy' for k, _, _ in materials)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive')
    print(import_demo(parser.parse_args().archive))
