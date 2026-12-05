# Публичный демостенд FactScope

После пуша в `main` GitHub Actions запускает существующие интеграционные тесты. После их успеха job `deploy-demo` передаёт по SSH проверенный коммит и запускает Compose. Проект `factscope-public` использует отдельную БД `factscope_demo`. Caddy публикует Streamlit. FastAPI слушает loopback, PostgreSQL доступен внутри сети Compose.

## Подготовить VPS один раз

На VPS нужны Docker Engine, Docker Compose v2, Bash, `tar`, `flock` и `sha256sum`. Пользователь выкладки должен запускать `docker compose` без интерактивного ввода. Проверьте доступ из своего терминала по `ssh obsidian@51.250.79.208` и сравните отпечаток ключа сервера с отпечатком из консоли VPS.

На чистой Ubuntu 26.04 администратор VPS может установить пакеты из репозитория Ubuntu:

```bash
sudo apt update
sudo apt install docker.io docker-compose-v2 docker-buildx
sudo systemctl enable --now docker
sudo usermod -aG docker obsidian
```

Группа `docker` даёт права уровня администратора через Docker Engine. Используйте её только для доверенного аккаунта выкладки. После изменения групп войдите по SSH заново.

В SSH-сессии на сервере выполните:

```bash
docker compose version
docker buildx version
docker info --format '{{.ServerVersion}}'
mkdir -p "$HOME/factscope/data/raw"
chmod 755 "$HOME/factscope/data/raw"
(
  umask 077
  set -C
  password=$(openssl rand -hex 24) || exit 1
  printf 'POSTGRES_PASSWORD=%s\n' "$password" > "$HOME/factscope/.env"
)
```

Последняя команда создаёт `.env` только при его отсутствии. Для существующего стенда сохраните действующий пароль его роли. Без домена адрес первого запуска — `http://51.250.79.208`. Для HTTPS направьте DNS домена на VPS, откройте 80 и 443 и добавьте в серверный `.env` строку `FACTSCOPE_SITE_ADDRESS=demo.example.org`. Без домена для публичного просмотра достаточно открыть TCP 80. Для выкладки GitHub Actions также нужен сетевой доступ к SSH на TCP 22.

Из корня репозитория на компьютере передайте уже проверенный архив:

```bash
scp data/raw/factscope-demo.zip obsidian@51.250.79.208:factscope/data/raw/factscope-demo.zip
ssh obsidian@51.250.79.208 'chmod 644 ~/factscope/data/raw/factscope-demo.zip'
```

## Настроить GitHub Actions

Создайте окружение `public-demo` в настройках репозитория и разрешите в нём ветку `main`.

| Имя | Где задать | Значение |
| --- | --- | --- |
| `DEMO_SSH_HOST` | Variable | `51.250.79.208` |
| `DEMO_SSH_USER` | Variable | `obsidian` |
| `DEMO_SSH_KNOWN_HOSTS` | Variable | Строка `51.250.79.208 ssh-ed25519 ...` с публичным **ключом сервера**, проверенным через консоль VPS. |
| `DEMO_PUBLIC_URL` | Variable | `http://51.250.79.208` или HTTPS-адрес домена. |
| `DEMO_SSH_PRIVATE_KEY` | Secret | Приватный ключ отдельной пары для Actions. Публичную часть этой пары добавьте в `~/.ssh/authorized_keys` пользователя `obsidian`. |

Ключ пользователя и ключ сервера выполняют разные задачи. Ключ сервера можно получить командой `cat /etc/ssh/ssh_host_ed25519_key.pub` в консоли VPS. В `DEMO_SSH_KNOWN_HOSTS` укажите IP, алгоритм и тело ключа. Приватный ключ добавляйте только в GitHub Actions Secrets. Доступ VPS к GitHub для скачивания репозитория не нужен, архив коммита передаётся из Actions.

## Проверить первую выкладку

После слияния в `main` дождитесь зелёных job `integration` и `deploy-demo`. На странице демо ожидается подтверждённая победа ООО «РЕГИОН-ЮГ» и материалы из новостей и вакансий. Пакет помечен как контрольный. При выгрузке запускаются миграции и однократный импорт архива, а плановый worker демостенду не нужен.

Релизы находятся в `~/factscope/releases/`, ссылка `~/factscope/current` указывает на последний запущенный релиз. Перед обновлением существующей БД скрипт сохраняет проверенный дамп в `~/factscope/backups/`. Том PostgreSQL, серверный `.env` и входной архив живут независимо от релизов. Обновление на одном VPS может кратко прервать доступ к интерфейсу. При сбое сначала смотрите журнал job `deploy-demo` и логи Compose. Учитывайте совместимость схемы БД перед возвратом к старому образу.
