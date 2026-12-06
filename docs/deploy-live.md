# Автоматическая выкладка FactScope на factscope.ru

Production: `https://factscope.ru`, VPS `217.60.143.133`. Источник релизов — только `main`, после успешной матрицы `integration`. До настройки инфраструктуры не включайте `DEPLOY_TARGET=live`.

## 1. Проверить уже работающий сервер

В консоли провайдера сверить IP, SSH-логин и публичный ключ SSH-сервера (`/etc/ssh/ssh_host_ed25519_key.pub`). Проверить Compose-проект, существующий контейнер PostgreSQL, его базу и том по [инструкции восстановления](data-recovery.md). Уточнить, запущен ли Caddy в Compose или на хосте. Не создавать пустую целевую БД и не удалять существующие тома.

Для Actions заведите отдельную пару SSH-ключей, не используйте личный приватный ключ. Установите публичный ключ в `authorized_keys` выбранного пользователя выкладки; приватный храните только в GitHub Secret. Проверяйте SSH-ключ сервера независимо от ключа пользователя. Пользователю выкладки нужны Docker Compose v2 и Python 3.9+ на Linux; доступ к Docker фактически даёт административные права, поэтому используйте доверенный аккаунт.

## 2. Серверный конфиг

В домашней директории пользователя выкладки создайте `factscope-live/target.json`. Для проверенного VPS с 6 895 102 компаниями, 2 событиями и существующим Caddy параметры следующие:

```json
{
  "project": "factscope-live",
  "database": "factscope_demo",
  "volume": "factscope-live_pgdata",
  "allow_legacy_demo_database": true,
  "env_file": "/opt/factscope/.env",
  "tender_input_dir": "/opt/factscope/data/raw",
  "msp_data_dir": "/opt/factscope/data/processed",
  "proxy": true
}
```

Историческое имя `factscope_demo` сохраняется без переименования; исключение разрешено исключительно для точной связки `factscope-live` / `factscope_demo` / `factscope-live_pgdata` и не отменяет проверку полного реестра перед обновлением. Существующий Compose Caddy сохраняет тома `factscope-live_caddy-data` и `factscope-live_caddy-config`. В серверном `.env` с правами `600` сохраняются действующие параметры подключения к БД, ML, локальных портов и источников. Архивы и конфигурация должны находиться вне каталога релизов.

## 3. GitHub Actions

В `Settings → Environments` создайте окружение `production` и разрешите deployment только из `main`. Укажите четыре Environment variables и один Environment secret в этом окружении:

| Тип | Имя | Значение |
|---|---|---|
| Variable | `LIVE_SSH_HOST` | `217.60.143.133` |
| Variable | `LIVE_SSH_USER` | Проверенный пользователь выкладки |
| Variable | `LIVE_SSH_KNOWN_HOSTS` | Строка known_hosts с IP и подтверждённым ключом сервера |
| Variable | `LIVE_PUBLIC_URL` | `https://factscope.ru` |
| Secret | `LIVE_SSH_PRIVATE_KEY` | Приватный ключ отдельной пары выкладки |

Только после проверки SSH, конфигурации сервера и DNS выставьте **переменную репозитория** `DEPLOY_TARGET=live` (`Settings → Secrets and variables → Actions → Variables`). Это переключает существующий workflow с demo на production. Пока переменная не установлена, существующая схема demo не меняется.

После слияния в `main` job `deploy-live` передаст проверенный коммит в `~/factscope-live/releases/<SHA>`. Сервер проверит целевой том и БД, соберёт образ, сделает резервную копию, применит миграции и обновит сервисы без пересоздания PostgreSQL. Резервные копии хранятся в `~/factscope-live/backups/`; `current` указывает на последний успешно обновлённый стек. GitHub Actions проверит публичный Streamlit по HTTPS. При сбое не удаляйте БД, проверьте журнал job и резервную копию. Автоматический откат схемы не предусмотрен.
