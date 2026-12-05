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

## Реестр МСП и автоматический сбор

Сначала подготовь локальный SQLite-снимок из ZIP ФНС. Импорт в PostgreSQL использует
готовый снимок `data/processed/msp.sqlite3` и настройки той же базы, что и worker.

```sh
python3 -m collectors.fns import data/raw/data-10112026-structure-12052026.zip
docker compose run --build --rm import-companies
docker compose run --build --rm worker python -m collectors.fns lookup 7103516368
TENDER_SOURCE=gosplan docker compose up -d --build worker
docker compose logs --tail=50 worker
```

Импорт повторно использует опубликованный снимок с той же версией и SHA-256. При
сбое обновления остаётся доступен предыдущий полностью загруженный реестр. Для
снимка в другом каталоге задай `MSP_DATA_DIR`. Параметры заказчика, периода и лимитов
ГосПлан можно задать по `.env.example`. Кеш сборщика хранится в томе `tender-cache`.

Для согласования с Максимом в режиме ГосПлан `extract_candidate(document)` получает
поля `RawDocument` и вложенный объект `document.protocol`. В нём доступны `source_id`,
`purchase_number`, `protocol_number`, `revision`, `source_status`, `kind`, `published_at`,
`received_at`, `event_date` и `participants`. Список по готовым ссылкам передаёт обычный
`RawDocument`. Поле `revision` в протоколе — версия конкретного документа ЕИС и может
быть пустым. Для `Candidate` нужен устойчивый ключ закупки и лота и порядок версий
самого события. Версия отдельного извещения об отмене может начинаться с единицы.
