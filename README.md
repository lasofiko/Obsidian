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
docker compose -p obsidian-registry-demo run --rm migrate alembic current
docker compose -p obsidian-registry-demo run --rm worker python -m backend.registry_demo
docker compose -p obsidian-registry-demo run --rm worker python -m backend.registry_demo
curl -fsS http://localhost:8000/api/companies/6163219921
curl -fsS http://localhost:8000/events
curl -fsS http://localhost:8000/api/triggers
curl -fsS 'http://localhost:8000/notifications?after=0'
docker compose -p obsidian-registry-demo run --rm -e OBSIDIAN_TEST_DB=1 worker python -m pytest -q
```

На пустой базе ожидается одна публикация, затем ноль обработанных записей.
Интерфейс доступен на localhost:8501. Интеграционный тест создаёт отдельную
схему PostgreSQL. Контрольный адаптер использует разметку DEV-01 и предназначен
для изолированной проверки хранения, правила и API.

### Проверка на живых данных

Используйте отдельный проект Compose. Если контрольный стенд запущен,
освободите порты командой `docker compose -p obsidian-registry-demo down`.
Для живого запуска нужны протокол, актуальная выгрузка Юли и настройки
модели в локальном `.env`: DEEPSEEK_API_KEY либо LLM_BASE_URL, LLM_MODEL и
LLM_API_KEY для совместимого шлюза. Модели передаётся текст протокола. В примере `companies.jsonl` содержит по одной
записи модели `shared.contracts.Company` на строку.

```sh
docker compose -p obsidian-live up -d --build api frontend
docker compose -p obsidian-live run --rm migrate alembic current
docker compose -p obsidian-live run --rm -T worker python -c 'import sys,json; from backend.repositories.registry import import_companies; import_companies(json.loads(line) for line in sys.stdin if line.strip())' < companies.jsonl
curl -fsS http://localhost:8000/health
curl -fsS -X POST http://localhost:8000/api/pipeline/run
curl -fsS http://localhost:8000/candidates
curl -fsS http://localhost:8000/events
curl -fsS http://localhost:8000/api/triggers
curl -fsS 'http://localhost:8000/notifications?after=0'
```

Проверьте ревизию Alembic (для этой версии — `0004 (head)`) и поле
`state` ручного запуска. Для приёмки откройте первичный протокол по ссылке
из события, сверьте цитату и ИНН победителя с записью
`GET /api/companies/{inn}`. Откройте http://localhost:8501 и нажмите
«Обновить ленту». Карточка должна содержать того же победителя и ссылку.
Сохраните последний ID уведомления. Повторите ручной проход на тех же
документах и запросите `/notifications?after=<последний ID>`: ожидается
пустой список, если новых документов и ревизий не поступало.

```sh
docker compose -p obsidian-live up -d worker
docker compose -p obsidian-live logs --tail=30 worker
curl -fsS http://localhost:8000/api/pipeline/status
```

Повторите последний запрос после интервала расписания (по умолчанию 60 с).
Новый ID прохода, заполненное `finished_at` и пустое `error` подтверждают
завершение следующего запуска. При ошибке проверьте поле `error` и журнал
worker. Для остановки выполните `docker compose -p obsidian-live down`.

Если автоматический сбор ещё не подключён, после загрузки реестра можно
обработать протокол вручную. Подайте JSON модели RawRecord (source,
source_url, source_record_id, text) с полным текстом оригинала. Программа
добавит документ в очередь и запустит проход по ожидающим документам через
ML Максима с поиском в PostgreSQL. Пустой ответ /events проверьте по
/candidates и /api/pipeline/status. В DEV-01 из development.json сохранён
лишь фрагмент текста; для живого прогона нужен исходный протокол с предметом,
номером закупки, обозначением лота и решением комиссии.

```sh
docker compose -p obsidian-live run --rm -T worker python -m backend.process_document < protocol.json
curl -fsS http://localhost:8000/events
curl -fsS http://localhost:8000/candidates
```

Проверка одного уже полученного протокола через штатный классификатор, PostgreSQL
и HTTP API из корня проекта:
```sh
./scripts/check-live-document.sh protocol.json companies.jsonl
```
Сценарий использует отдельный том проекта `obsidian-live-document`, API на 18000
и Streamlit на 18501. При `unverified` выводит причину и завершает проверку;
при `verified` сверяет ИНН, источник и правило опубликованной карточки.

## Загрузка полного реестра МСП и сбор закупок

Готовый локальный снимок ФНС `data/processed/msp.sqlite3` импортируется через
существующий репозиторий PostgreSQL. Чтобы заново создать снимок из ZIP ФНС,
запусти `python3 -m collectors.fns import ПУТЬ_К_ZIP`. Можно указать другой каталог
со снимком через `MSP_DATA_DIR`.

```sh
docker compose run --build --rm import-companies
TENDER_SOURCE=gosplan docker compose up -d --build worker
docker compose logs --tail=50 worker
```

При повторном импорте той же версии и SHA-256 результат — `already_loaded`.
Прерванное обновление оставляет доступным предыдущий снимок. Настройки списка
ссылок, заказчика, периода и лимитов ГосПлан есть в `.env.example`.

Для согласования с Максимом сборщик ГосПлан передаёт `RawRecord`. В очередь
попадают `published_at`, `collected_at` и `metadata.protocol`. В `extract_candidate`
исходный `text` остаётся текстом источника, а метаданные доступны через
`getattr(document, "metadata", {}).get("protocol")`. В объекте есть номер закупки,
номер протокола, версия документа, тип и статус, дата события и участники с ролями.
Версию протокола следует отличать от `Candidate.revision`: отдельный документ об
отмене может снова иметь версию `1`, а ключ события должен связывать закупку и лот.
Для свежего протокола `32616569648` номер лота берётся из структурированных данных
ЕИС, а в оригинале победитель указан в строке с `ИНН/КПП`. Использование этих полей
при проверке доказательств и отслеживании отмен требует согласования с Максимом.
