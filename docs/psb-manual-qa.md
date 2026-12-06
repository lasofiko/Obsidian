# Приёмка FactScope на ветке dev

Используй psb-cases-v3.json из data/evaluation. В наборе 16 сценариев. Для семи сценариев T01–T07 заданы девять шагов проверки текущего P0. У остальных qa_scope равен reference_only. business_expected сохраняет ожидания исходного набора, expected_api описывает текущий контракт. Для разработки Максиму передаётся development.json. Отложенный holdout остаётся у QA.

## Подготовка стенда

Выполняй команды из корня репозитория в PowerShell. Нужен Docker Compose и подключённая модель для штатного ML. Отдельное имя Compose сохраняет состояние проверок отдельно от рабочего проекта. Для повторного прогона с чистым состоянием используй новое имя и свободный порт.

```powershell
$env:FACTSCOPE_API_PORT = '18000'
docker compose -p factscope-qa up -d --build api
$api = 'http://localhost:18000'
Invoke-RestMethod "$api/health"
$fixtures = Get-Content data/evaluation/psb-cases-v3.json -Raw -Encoding UTF8 | ConvertFrom-Json
$companies = $fixtures.fixture_companies | ForEach-Object { ConvertTo-Json -InputObject $_ -Compress -Depth 20 }
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$companies | docker compose -p factscope-qa run --rm --no-deps -T worker python -c "import json,sys; from backend.repositories.registry import import_companies; import_companies((json.loads(line) for line in sys.stdin if line.strip()), control_dataset=True)"
Invoke-RestMethod "$api/api/companies/9900000024"
```

## Один шаг проверки

```powershell
$case = $fixtures.cases | Where-Object id -eq 'T02'
$before = @(Invoke-RestMethod "$api/notifications" | ForEach-Object { $_ })
$cursor = if ($before.Count) { ($before.id | Measure-Object -Maximum).Maximum } else { 0 }
$case.documents[0] | ConvertTo-Json -Depth 20 -Compress |
    docker compose -p factscope-qa run --rm --no-deps -T worker python -m backend.process_document
Invoke-RestMethod "$api/api/pipeline/status"
Invoke-RestMethod "$api/candidates" | Where-Object document_id -eq $case.documents[0].source_record_id
Invoke-RestMethod "$api/events"
Invoke-RestMethod "$api/notifications?after=$cursor"
```

Сверяй candidate.status и outcome с expected_api. В ленте найди событие по ИНН и источнику. Для точной сверки вычисли SHA-256 ключа event_key и запрашивай /api/events/{event_id}. У подтверждённой карточки проверь triggers[].rule_id, triggers[].product, reason и sources. /api/triggers отдаёт тип sale, тогда как вложенный триггер модели Event имеет тип product.

Если два подтверждённых протокола одной закупки, лота и ревизии называют разные ИНН, карточка и продукт исчезают из `/events` и `/api/triggers`. Клиент, который уже отобразил карточку, получает через `/notifications?after=<id>` запись с `kind=winner_conflict`. По её `event_id` можно убрать карточку, а в `payload.reason` и `payload.inns` посмотреть причину и спорные ИНН. В `/candidates` у протоколов будет `outcome=winner_conflict`. Официальная отмена по-прежнему передаётся как `cancelled`.

Для T04 и T07 обработай оба документа по порядку, используя индекс 0 и затем 1. Перед каждым шагом обновляй курсор уведомлений. После отмены должна исчезнуть карточка этой закупки и появиться cancelled. После повтора должна остаться одна карточка без нового уведомления. Если база общая для нескольких случаев, считай события выбранной закупки, а не все элементы ленты.

При ошибке сохрани версию dev, ID сценария и шаг, исходный JSON или URL, ожидаемый и фактический результат, запись кандидата, карточку и уведомления. Если pipeline/status показывает ошибку модели или БД, отметь проверку как заблокированную. Причину отказа анализируй по candidates после успешной обработки.

## Демонстрация

Покажи T02 с ИНН победителя, причиной и источником, затем T03 без карточки. На текущем dev интерфейс получает /events и показывает причину. Наличие названия продукта в интерфейсе проверяй отдельно от ответа API. Для презентации используй цифры только завершённых проверок.
