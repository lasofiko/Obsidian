# FactScope

Инструмент для поиска и анализа значимых событий компаний МСП. Проект команды **Obsidian** для хакатона МАИ и ПСБ.

FactScope собирает сведения из открытых источников, определяет компанию по ИНН, проверяет событие и формирует банковский сигнал. Например, победа в строительном тендере может стать поводом предложить кредит на исполнение контракта. В карточке сохраняются причина рекомендации и ссылка на первоисточник.

## Что есть сейчас

- Реестр компаний, очередь документов и хранение событий в PostgreSQL.
- ML-модуль для извлечения и проверки итогов строительных закупок.
- Правила формирования сигналов, обработка повторов и отмен.
- FastAPI, периодический worker и уведомления.
- Конструктор целевой выборки в Streamlit: фильтры, статистика и CSV-выгрузки.

Конструктор пока работает на демонстрационных данных. Отдельный режим `api` показывает подтверждённые события из backend. Автоматический сбор источников и дополнительные типы сигналов находятся в разработке.

## Запуск

Понадобятся Docker и Docker Compose. Все команды выполняются из корня проекта.

```bash
cp -n .env.example .env
docker compose -p factscope up -d --build api frontend
```

- Интерфейс: http://localhost:8501
- API и Swagger: http://localhost:8000/docs
- Проверка БД: http://localhost:8000/health

Миграции Alembic применяются автоматически перед запуском API.

Если порты заняты, можно передать `FACTSCOPE_API_PORT=18000` и `FACTSCOPE_UI_PORT=18501` перед командой запуска. Чтобы открыть ленту реальных событий, задайте `FACTSCOPE_FRONTEND_MODE=api` и перезапустите сервис frontend:

```bash
FACTSCOPE_FRONTEND_MODE=api docker compose -p factscope up -d frontend
```

## Проверка MVP

Контрольный адаптер использует размеченный фрагмент протокола DEV-01 и запись реестра. Ключ LLM для него не требуется.

```bash
docker compose -p factscope run --rm worker python -m backend.registry_demo
docker compose -p factscope run --rm worker python -m backend.registry_demo
curl -fsS http://localhost:8000/api/stats
curl -fsS http://localhost:8000/events
curl -fsS http://localhost:8000/api/triggers
curl -fsS 'http://localhost:8000/notifications?after=0'
```

На пустой базе первый проход создаёт одно событие, один триггер и одно уведомление. Повтор не создаёт дублей. Это проверка backend с контрольным адаптером; штатная обработка через LLM проверяется отдельно.

Тесты (включая PostgreSQL):

```bash
docker compose -p factscope run --rm -e FACTSCOPE_TEST_DB=1 worker python -m pytest -q tests ml frontend
```

Для ручной проверки отмены и повторной обработки также доступен `backend.demo` со сценариями `verified`, `unverified`, `unavailable` и `cancelled`. Запускайте их на отдельном стенде.

## Обработка реального протокола

В `.env` необходимо задать `DEEPSEEK_API_KEY` либо параметры совместимого шлюза `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`. Ключи не добавляем в Git.

Для проверки нужны полный текст протокола в JSON модели `RawRecord` и записи реестра МСП в JSONL модели `Company`. Форматы описаны в [shared/contracts.py](shared/contracts.py).

```bash
./scripts/check-live-document.sh protocol.json companies.jsonl
```

Скрипт запускает отдельный стенд на портах 18000 и 18501, загружает реестр, обрабатывает документ через ML и сверяет публикацию и повтор. При подключённом сборщике периодическую обработку можно запустить командой `docker compose -p factscope up -d worker`.

Остановка основного стенда: `docker compose -p factscope down`. Данные в томе сохраняются.

> После переименования новые стенды запускаются с префиксом `factscope`. Уже созданные проекты Compose можно обслуживать по их прежним именам. Имена существующей БД, пользователя и технический канал уведомлений сохранены для совместимости.

## Структура

| Каталог | Назначение |
| --- | --- |
| `collectors/` | Получение документов и данных реестра |
| `ml/` | Классификация, идентификация и проверка |
| `backend/` | Очередь, правила, хранение, API и worker |
| `shared/`, `migrations/` | Контракты и миграции базы |
| `configs/` | Правила банковских сигналов |
| `frontend/` | Streamlit и конструктор выборки |
| `data/evaluation/`, `tests/` | Контрольные примеры и тесты |

Стек: Python 3.12, FastAPI, PostgreSQL, SQLAlchemy, Alembic, APScheduler, Streamlit, Plotly, pytest и Docker Compose.

## Команда

- Софья — тимлид, backend и интеграция.
- Максим — ML и проверка событий.
- Юля — источники данных и реестр МСП.
- Анджелла — бизнес-правила, QA и интерфейс.

[Архитектура](docs/architecture.md) · [Контрольные данные](data/evaluation/README.md) · [Ручная приёмка](docs/psb-manual-qa.md) · [Правила работы](AGENTS.md)
