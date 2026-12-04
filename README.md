# Obsidian

[Архитектура, схема данных и границы модулей](docs/architecture.md)

## Проверка backend на тестовом протоколе

Команды рассчитаны на Docker Compose. Отдельное имя проекта создаёт отдельный том
для демонстрационной базы. Первый прогон на пустой базе публикует одно событие.

```sh
docker compose -p obsidian-demo up -d --build api
docker compose -p obsidian-demo run --rm worker python -m backend.demo verified
curl -s http://localhost:8000/events
docker compose -p obsidian-demo run --rm worker python -m backend.demo verified
docker compose -p obsidian-demo run --rm worker python -m backend.demo unverified
curl -s http://localhost:8000/candidates
docker compose -p obsidian-demo run --rm worker python -m backend.demo unavailable
docker compose -p obsidian-demo run --rm worker python -m backend.demo cancelled
docker compose -p obsidian-demo run --rm worker python -m backend.demo verified
curl -s http://localhost:8000/events
curl -s http://localhost:8000/notifications
docker compose -p obsidian-demo down
```

Ожидание для ключа `demo:42:1` — одна публикация с правилом
`tender_winner_credit`, затем одна отмена. После отмены повтор первой ревизии
оставляет ленту пустой. Том сохраняет ревизии между запусками.

## Подключение модулей

- Юля предоставляет `collectors.tenders.collect_documents()`. Функция возвращает
  итерируемую последовательность документов с полями `document_id`, `source`
  (название `name` и ссылка `url`) и `text`. Временная ошибка источника — `OSError`.
- Максим предоставляет `ml.extractor.extract_candidate(document)`. На входе
  объект `RawDocument`. На выходе кандидат со статусом и причиной. Для подтверждения
  нужны устойчивый ключ события, ревизия, ИНН проверенной компании, название,
  тип события, описание и точная цитата. Отмена использует тот же ключ и следующую
  ревизию. Содержимое одной ревизии должно быть неизменным.
- Правила Анджеллы хранятся в `configs/triggers.yaml`. Streamlit получает
  подтверждённые события со списком сработавших правил через `GET /events`.
- Обычный запуск API и периодического сборщика — `docker compose up -d --build api worker`.
  Compose применяет миграции Alembic перед запуском API и worker.

### Реестр, входная очередь и API

Миграции 0002–0003 расширяют существующую схему. Настройки подключения
берутся из PGHOST, PGDATABASE, PGUSER и PGPASSWORD. Python контейнера — 3.12.

Юля передаёт записи через `backend.repositories.registry.import_companies(iterable)`.
Модель `shared.contracts.Company` требует ИНН, имя и дату актуальности.
ОКВЭД передаются строками. Обновление одной компании заменяет её набор кодов.
Загрузчик принимает поток, фиксирует пакеты и пропускает более старые записи.
Удаление компаний, выбывших из полного реестра, пока требует отдельной процедуры.

Максиму доступны `get_company_by_inn(inn)` (Company или None),
`find_companies_by_name(name, region=None)`, `find_companies_by_okved(okved)`
и `get_company_candidates(name, region=None, okved=None)` (списки Company).
Название сравнивается после нормализации Unicode, регистра и пробелов, ОКВЭД — точно.
`backend.repositories.documents.pending_records(limit=100)` возвращает пары ID и RawRecord.
Для интеграции нового обработчика используйте `process_queue(collect=..., extract=...)`
из backend.processing. Collector возвращает RawRecord или прежний RawDocument.
Обработчик принимает (id, RawRecord) и возвращает EventCandidate. По умолчанию вызывается
согласованный extract_candidate(RawDocument). Пример обоих направлений — backend/registry_demo.py.
Состояния ambiguous, sector и conflicting сохраняются без продуктового сигнала.
Семантическое решение и выбор ИНН остаются в ML.

Анджелле доступны GET /api/events (список прежних Event, фильтры inn и event_type),
/api/events/{event_id} (включая дополнительные источники), /api/triggers
(список shared.contracts.Trigger, фильтр inn). Оба списка поддерживают limit
1–200 и offset от 0. /api/companies/{inn} возвращает Company или 404.
GET /api/stats возвращает companies, events, triggers и pending.
GET /api/pipeline/status возвращает последнюю запись запуска или null.
POST /api/pipeline/run выполняет один проход синхронно. При занятом worker
возвращает state=busy. GET /health проверяет подключение к БД.
Примеры ответов и типы доступны в /docs. Для уведомлений используется прежний
GET /notifications?after=0. В составе Event тип продукта по-прежнему product,
в отдельном списке сигналов — sale.

Проверка с **тестовым адаптером** на историческом фрагменте DEV-01 и записи
ФНС из контрольной выборки. Для демонстрации используйте отдельный том и свободные порты:

```sh
docker compose -p obsidian-registry-demo up -d --build api frontend
docker compose -p obsidian-registry-demo run --rm worker python -m backend.registry_demo
docker compose -p obsidian-registry-demo run --rm worker python -m backend.registry_demo
curl -s http://localhost:8000/api/triggers
docker compose -p obsidian-registry-demo run --rm -e OBSIDIAN_TEST_DB=1 worker python -m pytest -q
```

На пустой базе ожидается одна публикация, затем ноль обработанных записей.
Интерфейс доступен на localhost:8501. Интеграционный тест создаёт отдельную
схему PostgreSQL. Контрольный адаптер использует разметку DEV-01 и предназначен
для изолированной проверки хранения, правила и API.
