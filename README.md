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
