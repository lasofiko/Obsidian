# Аудит и безопасное восстановление данных FactScope

Пункты 1–3 и 6–7 фиксируют диагностику на 06.12.2026 для коммита `df1d74bf6ccab28d26587a1170f208e3e5512204`. Имена контейнеров, порты и пути в этих пунктах относятся к тому стенду. Действующий порядок запуска и обновления описан в [README](../README.md) и [инструкции live](live-start.md).

## 1. Причина пустого сайта на момент диагностики

Одновременно работают несколько независимых Compose-проектов. Текущий `.env` выбирает `factscope-local-df5d7af2`, БД `factscope_demo`, порты 28000/28501. Этот API возвращает `{"companies":0,"events":0,"triggers":0,"pending":4}`. Worker сообщает `waiting_for_registry=true` и ошибку доступа к ГосПлану. Сами сервисы healthy.

Проверены другие работающие API:

| Проект / адрес API | Компании | События | Триггеры | Очередь | Наблюдения из демо |
|---|---:|---:|---:|---:|---:|
| factscope-local-df5d7af2 / 28000 | 0 | 0 | 0 | 4 | 0 |
| factscope-live / 28001 | 6 895 102 | 2 | 2 | 20 | Не применимо |
| factscope-data-demo / 20000 | 1 | 1 | 1 | 0 | 8 |
| factscope-stage / 18000 | 1 | 1 | 1 | 0 | API не поддерживает |
| obsidian-registry-demo / 19000 | 1 | 1 | 1 | 0 | API не поддерживает |
| Старый API / 8000 | Не проверено | 1 | Не проверено | Не проверено | Не проверено |

Порты действующих контейнеров подтверждены HTTP-запросами, а live — также выводом Docker и SQL пользователя. Рабочие адреса:

- Полный реестр и реальные подтверждённые сигналы: http://127.0.0.1:28502/?page=feed
- Старые демонстрационные наблюдения: http://127.0.0.1:20501/?page=feed
- Пустой локальный стек с новым каталогом: http://127.0.0.1:28501/?page=feed

В live API /events и /api/selection возвращают одни и те же две активные карточки. В старом демо /api/demo/observations возвращает три новостных наблюдения и пять вакансий; вместе с одним подтверждённым тендером это прежние девять записей, а не девять подтверждённых банковских сигналов. Ни live, ни старое демо пока не имеют нового /api/trigger-catalog (404). Новый API на 28000 имеет 64 правила, но использует пустой реестр.

## 2. Найденные данные

| Абсолютный путь | Размер | Содержимое и состояние |
|---|---:|---|
| `/Users/sofa/PycharmProjects/Obsidian/data/raw/data-10112026-structure-12052026.zip` | 2 169 961 249 B | 7 661 XML, исходный снимок ФНС; SHA-256 совпадает с отчётом импорта |
| `/Users/sofa/PycharmProjects/Obsidian/data/processed/msp.sqlite3` | 4 583 243 776 B | 6 895 102 уникальных ИНН; 4 862 168 ИП и 2 032 934 организации; нормализованный снимок от 10.11.2026 |
| `/tmp/factscope-live.dump` | 840 723 485 B | PostgreSQL custom, БД factscope_live, 16.16, Alembic 0009, создан 05.12.2026 16:13 МСК; оглавление и данные читаются |
| `/Users/sofa/PycharmProjects/Obsidian/backups/postgres.61w2tzU2.dump` | 845 B | Ранний практически пустой дамп factscope_demo, 4 TOC entries; не использовать для восстановления полного реестра |
| `/Users/sofa/PycharmProjects/Obsidian/data/raw/factscope-demo.zip` | 444 382 B | 1 контрольная запись реестра, 1 реальный тендер с PDF, 4 исходных новости и 4 результата контрольной разметки, 5 вакансий |
| `/Users/sofa/PycharmProjects/Obsidian/data/processed/news.jsonl` | 60 494 B | 10 исходных новостей Корпорации МСП, все со статусом new; нет корректного ИНН в тексте (отдельный поиск контрольной суммы), не гарантируют публикуемый сигнал |
| `/Users/sofa/PycharmProjects/Obsidian/data/processed/news-events.jsonl` | 0 B | Результаты ML отсутствуют; файл не утерян |
| `/Users/sofa/PycharmProjects/Obsidian/data/raw/rad-fallback.json` | 2 277 B | Один manifest; содержит ссылки и метаданные, не самостоятельный архив оригинала |
| `/tmp/obsidian-dev01-original.pdf` | 430 310 B | Оригинал контрольного тендера; его копия также находится в демо-архиве |
| `/tmp/factscope-live-32616569648.docx` | 60 582 B | Сохранённый оригинал закупки; повторно проверять происхождение и признаки |
| `/tmp/obsidian-live-inputs/protocol.json`, `companies.jsonl` | 24 445 + 302 B | Ранний контрольный вход, не полный реестр |
| `/tmp/factscope.tar.gz`, `/tmp/factscope-5025abc.tar.gz` | 7 665 129 + 1 655 378 B | Архивы кода; inspected tar listings, не содержат полного SQLite/дампа |

В SQLite `PRAGMA quick_check` вернул `ok`; число ИНН с отсутствующей/неправильной длиной — 0. Первичный ключ по ИНН обеспечивает уникальность; при нормализации 391 дубль отброшен из 6 895 493 исходных записей. Таблицы companies, company_names, company_activities, snapshot, индекс первичного ключа. Архив проверен поточным SHA-256, без распаковки заново; оригинальный хеш совпал. Данные и резервные копии не переписывались.

В collectors имеются 18 записей procurement_corpus.json и 1 tender_protocols.json. В data/evaluation — контрольные наборы 3/5/3/6/6 примеров (development, holdout, v1/v2/v3). В tests/fixtures — архивы судебных и отраслевых контрольных данных. Они не являются источником production-заполнения автоматически. Отдельных реальных финансовых выгрузок/Parquet в обследованной папке проекта не обнаружено.

## 3. База factscope_live — источник для восстановления

SQL, полученный в контейнере `factscope-live-db-1`:

- PostgreSQL 16.16; размер 20 GB; public, Alembic 0009.
- Полный снимок реестра есть, контрольный снимок отсутствует. 6 895 102 компании; в резервной копии точно 79 905 159 строк company_okveds (оценка PostgreSQL живого стенда 79 905 180).
- 31 raw_records ЕИС 223-ФЗ, 11 обработано, 20 ожидают; 2 active events, 3 event_sources, 2 triggers, 2 notifications.
- 11 company_events: 8 unverified, 1 already_processed, 2 published. В candidate_results 10 записей (8 unverified, 1 already_processed, 1 published); это другой ключ учёта, а не число исходных документов.
- Все 2 события имеют компанию в действующем снимке и триггер. ИНН 3663143778 (ООО «ЭНЕРГОИНЖИНИРИНГ») и 7103516368 (ООО «ЛЕГИОНЭНЕРГО») подтверждены также в SQLite. Продукт: кредит на исполнение контракта.
- 424 прохода worker на момент SQL, 423 с ошибками; последний на момент следующего API-опроса завершил работу с ошибками: ГосПлан недоступен, все 20 ожидающих документов требуют внешней модели. Это не отсутствие реестра. Семь непринятых результатов относятся к ИНН 6163138013, которого нет в полном SQLite; восьмой документ вне сценария строительной закупки.
- Дамп содержит по COPY-строкам точно 6 895 102 компании, 79 905 159 ОКВЭД, 31 raw_records, 11 company_events, 2 events, 2 triggers, 3 event_sources, 2 notifications, 127 pipeline_runs, 0 demo_materials. Полноценное тестовое восстановление не выполнено, но секции всех перечисленных таблиц декомпрессированы без ошибок.

Пользователь подтвердил наличие всех томов: factscope-live_pgdata, factscope-data-demo_pgdata, factscope-local-df5d7af2_pgdata, factscope-stage_pgdata, obsidian-check_pgdata, obsidian-demo_pgdata, obsidian-registry-demo_pgdata; отдельные tender-cache у четырёх factscope-проектов. Docker Engine разрешён в пользовательском терминале, но не в среде агента. Поэтому фактические mounts и SQL остальных баз необходимо проверять владельцем, не делать предположений о составе старых томов. Один том нельзя подключать к двум PostgreSQL одновременно.

## 4. Безопасный запуск нового кода с уже существующей БД

Если нужен сайт прямо сейчас, достаточно открыть 28502. Ничего восстанавливать не требуется.

Для обновления локального live-стенда до текущего кода (без деплоя) сначала сохраните свежий дамп. Команды для терминала в корне проекта:

```bash
mkdir -p backups
umask 077
facts_backup=$(mktemp backups/factscope-live.XXXXXXXX)
docker exec -i factscope-live-db-1 sh -ec 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$facts_backup" &&
docker exec -i factscope-live-db-1 pg_restore -l < "$facts_backup" >/dev/null &&
mv "$facts_backup" "$facts_backup.dump"
```

При ошибке остановиться. Не удалять неудачный файл автоматически. Не использовать старый дамп поверх живой базы.

Создайте отдельный локальный конфиг, сохраняя исходный `.env` и его пароль:

```bash
cp -n .env .env.live
nano .env.live
```

В `.env.live` выставить следующие значения, **сохранить действующий пароль именно роли live PostgreSQL** (если он отличается от текущего, ввести известный пароль владельцем стенда; не печатать его):

```dotenv
COMPOSE_PROJECT_NAME=factscope-live
POSTGRES_DB=factscope_live
POSTGRES_USER=obsidian
FACTSCOPE_API_PORT=28001
FACTSCOPE_UI_PORT=28502
FACTSCOPE_FRONTEND_MODE=api
FACTSCOPE_DEMO_DATA=0
API_URL=http://api:8000
TENDER_LOCAL_ONLY=1
MSP_DATA_DIR=./data/processed
TENDER_INPUT_DIR=./data/raw
NEWS_ARCHIVE_AUTO=1
```

Проверьте конфигурацию без печати секретов и существующий том:

```bash
docker volume inspect factscope-live_pgdata --format '{{.Name}}'
docker compose --env-file .env.live -p factscope-live config --quiet
docker compose --env-file .env.live -p factscope-live config --format json | python3 -c 'import json,sys; c=json.load(sys.stdin); print(c["name"],c["volumes"]["pgdata"]["name"],c["services"]["api"]["environment"]["PGDATABASE"])'
```

Ожидается `factscope-live factscope-live_pgdata factscope_live`. Убедитесь, что API с этими реквизитами может подключиться (только SELECT, без миграций):

```bash
docker compose --env-file .env.live -p factscope-live run --rm --no-deps -T migrate python -c 'from backend.repositories.registry import engine; from sqlalchemy import text; c=engine.connect(); assert c.scalar(text("select current_database()"))=="factscope_live"; assert c.scalar(text("select exists(select 1 from company_registry_snapshot)")); print("live connection OK"); c.close()'
```

Только после успешной проверки и свежего дампа обновить существующий проект:

```bash
docker compose --env-file .env.live -p factscope-live stop worker api frontend
docker compose --env-file .env.live -p factscope-live up -d --build --wait
make data-status DC='docker compose --env-file .env.live -p factscope-live'
curl -fsS http://127.0.0.1:28001/api/stats
curl -fsS http://127.0.0.1:28001/api/trigger-catalog | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["rules"]))'
```

Ожидаемая ревизия 0012 после миграций. Существующие 6 895 102 компании, 2 карточки и 31 документ должны сохраниться (числа могут расти при штатной обработке). При миграции не пересоздавать том. После последующих запусков ВСЕГДА использовать тот же env-file и project; обычный `make up` с другим .env открывает другой том.

## 5. Повторная обработка без повторного сбора

Состояние 20 ожидающих строк сохраняется в live. Для повторной обработки очереди без запроса к ГосПлану используйте существующую функцию `process_queue(collect=lambda: [])` в отдельном проходе; сначала остановите штатный worker, после завершения снова запустите его. Например, после обновления:

```bash
docker compose --env-file .env.live -p factscope-live stop worker
docker compose --env-file .env.live -p factscope-live run --rm --no-deps -T -e TENDER_LOCAL_ONLY=1 worker python -c 'from backend.processing import process_queue; print(process_queue(collect=lambda: []))'
docker compose --env-file .env.live -p factscope-live start worker
```

При TENDER_LOCAL_ONLY=1 документы, которым требуется внешняя модель, остаются в очереди. Для их полного извлечения отдельно проверить доступ и бюджет настроенного LLM, тогда разрешить TENDER_LOCAL_ONLY=0. Не переобрабатывать весь многомиллионный реестр. Для пересчёта каталога прежде выполнить dry-run `python -m backend.reapply_rules` внутри worker с нужным env-file; применять `--apply` только после проверки результата и резервной копии.

Новости не скачивать повторно. Парсер ML запускается отдельно; перед изменением существующих архивов создать их копии, включая retry-state при наличии. `python -m ml.news_parser --input data/processed/news.jsonl --output data/processed/news-events.jsonl --limit 10` требует настроенного LLM и не обещает появление карточек при отсутствии ИНН/даты/доказательства. Новый worker автоматически подхватит пару архивов с read-only mount. Демо-аннотации не заменяют реальный вывод ML. Одиночная вакансия не доказывает расширение штата.

Если действующий live-том всё же отсутствует на другой машине, восстановить только в новый Compose-проект с отдельной БД и уникальным volume по инструкции [operations.md](operations.md). Перед восстановлением подтвердить, что база пустая, и сверить `pg_restore -l`; после него миграции и сравнение счетчиков. SQLite импортировать только когда найденный дамп/живой снимок недоступен — 6,9 млн записей уже существуют.

## 6. Сервер

Read-only SSH к ранее указанному 147.45.159.231:22 завершился Operation not permitted. Ни базы, ни развертывание не изменялись. Скрипт GitHub public-demo в репозитории настраивает иной проект `factscope-public`/factscope_demo и отдельный каталог `$HOME/factscope`, что не подтверждает состояние фактического сервера /opt/factscope.

На сервере сначала выполнить `cd /opt/factscope; docker compose ls; docker ps -a; docker volume ls`, проверить выбранный контейнер, `docker port`, имя БД и версию. SQL из scripts/data-status.sql можно подать через SSH в STDIN выбранного DB-контейнера, не копируя и не восстанавливая данные. Обновление/переключение сервера требует отдельного решения после сравнения.

## 7. Проверки и локальные исправления

- Добавлены `make data-status` и `scripts/data-status.sql` — внутренняя диагностика в read-only транзакции; успешный запуск на live-DB подтверждён пользователем. Публичный API не расширен. Запрос компаний точный; для остальных больших таблиц статистика обозначена как оценочная.
- Worker обнаруживает существующий архив news.jsonl + news-events.jsonl, если явно не задана другая пара; тест показал падение до исправления и проходит после. Не вызывает модель и ничего не пишет в файлы.
- Сохранены предшествующие локальные исправления фильтра source и тесты. Весь локально доступный набор: 460 passed, 62 skipped, 114 subtests. Docker Compose config и git diff --check проходят. Полный Docker тест/миграция живой базы не выполнялись агентом из-за запрета доступа к Engine.
- Обновление живого приложения, резервное копирование новой ревизии, обработка очереди и сквозное отображение новых рекомендаций остаются шагами пользователя; числовые показатели выше представляют существующий рабочий live, не результат выполненной миграции.
