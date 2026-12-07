"""Rebuild the application on a verified existing PostgreSQL volume.

Never creates, replaces or restarts the database container during an upgrade.
No demo import. Passwords are passed through the environment, never printed.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request


ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = "/var/lib/postgresql/data"
APP_SERVICES = ("worker", "api", "frontend", "sources")
BACKUP_TABLES = ("alembic_version", "companies", "events", "raw_records", "triggers")


def validate_mount(mounts, volume):
    data = [mount for mount in mounts if mount["Destination"] == DATA_PATH]
    if len(data) != 1 or data[0].get("Type") != "volume" or data[0].get("Name") != volume:
        raise ValueError("Контейнер PostgreSQL не использует ожидаемый существующий том")


def validate_config(config, project, database, volume, app_image=None):
    services = config["services"]
    if config["name"] != project or config["volumes"]["pgdata"]["name"] != volume:
        raise ValueError("Compose указывает не на ожидаемый проект или том")
    db = services["db"]
    env = db["environment"]
    mounts = [v for v in db["volumes"] if v["target"] == DATA_PATH]
    if (len(mounts) != 1 or mounts[0]["type"] != "volume" or mounts[0]["source"] != "pgdata"
            or env["POSTGRES_DB"] != database or not env.get("POSTGRES_PASSWORD")):
        raise ValueError("Неверная конфигурация PostgreSQL")
    for service in ("migrate", "api", "worker"):
        settings = services[service]["environment"]
        if (settings.get("PGHOST") != "db" or settings.get("PGDATABASE") != database
                or settings.get("PGUSER") != env["POSTGRES_USER"]
                or settings.get("PGPASSWORD") != env["POSTGRES_PASSWORD"]):
            raise ValueError(f"{service}: подключение не соответствует выбранной БД")
    ui = services["frontend"]["environment"]
    if (ui.get("API_URL"), ui.get("FACTSCOPE_FRONTEND_MODE"), ui.get("FACTSCOPE_DEMO_DATA")) != (
            "http://api:8000", "api", "0"):
        raise ValueError("Frontend должен использовать актуальный API без демонстрационных данных")
    for service in ("api", "worker", "migrate", "frontend", "sources"):
        if services[service].get("image") != (app_image or f"{project}-app"):
            raise ValueError(f"{service}: имя образа не соответствует выбранному проекту")
    sources = services.get("sources", {}).get("environment", {})
    if int(sources.get("NEWS_PARSE_INTERVAL_SECONDS", "0")) > 0:
        configured = (sources.get("LLM_API_KEY") and sources.get("LLM_MODEL")
                      if sources.get("LLM_BASE_URL") else sources.get("DEEPSEEK_API_KEY"))
        if not configured:
            raise ValueError("Новостной ML включён, но настройки модели отсутствуют в sources")


def validate_publication(before, after, selection_count, rules, expected_rules=74):
    if before["companies"] <= 0 or after["companies"] != before["companies"]:
        raise ValueError("Число компаний изменилось после обновления")
    if after["events"] != before["events"]:
        raise ValueError("Число сохранённых событий изменилось после обновления")
    visible_events = after.get("visible_events")
    if type(visible_events) is not int or not 0 <= visible_events <= after["events"]:
        raise ValueError("API вернул неверное число событий, доступных в ленте")
    if selection_count != visible_events:
        raise ValueError("Число событий в ленте не совпадает с данными API")
    if rules != expected_rules:
        raise ValueError("API использует неактуальный каталог триггеров")


def backup_before_migration(dc, backup):
    running = dc("ps", "--status", "running", "--services", *APP_SERVICES, capture=True).stdout.split()
    try:
        collectors = [service for service in running if service in ("worker", "sources")]
        web = [service for service in running if service in ("api", "frontend")]
        if collectors:
            dc("stop", *collectors)
        if web:
            dc("stop", *web)
        # The recovery point must include the last commits accepted by the application.
        backup()
    except Exception:
        if running:
            try:
                dc("start", *running)
            except (subprocess.CalledProcessError, OSError):
                print("Не удалось вернуть прежние сервисы после сбоя резервного копирования.", file=sys.stderr)
        raise
    return running


def save_database_backup(run, container, project, database, backup_dir):
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=f"{project}.", suffix=".partial", dir=backup_dir, delete=False) as file:
        backup = Path(file.name)
        try:
            run(["docker", "exec", container, "sh", "-ec",
                 'exec pg_dump -U "$POSTGRES_USER" -d "$1" -Fc', "backup", database], stdout=file)
            os.fsync(file.fileno())
            with backup.open("rb") as dump:
                toc = run(["docker", "exec", "-i", container, "pg_restore", "-l"],
                          capture=True, stdin=dump).stdout
            if f"dbname: {database}" not in toc or not all(f"TABLE DATA public {t} " in toc for t in BACKUP_TABLES):
                raise ValueError("Резервная копия не содержит ожидаемую БД и таблицы")
            completed = backup.with_suffix(".dump")
            backup.rename(completed)
            return completed
        finally:
            backup.unlink(missing_ok=True)


def recover_application(dc, previous_dc, running, *, recreated, same_revision, proxy):
    if not same_revision:
        print("Ревизия БД отличается. Для восстановления нужен релиз, совместимый с текущей схемой.",
              file=sys.stderr)
        return
    if not recreated:
        if running:
            dc("start", *running)
    elif previous_dc is not None:
        previous_services = (*running, "proxy") if proxy else running
        if previous_services:
            previous_dc("up", "-d", "--no-deps", "--no-build", "--wait", *previous_services)
    else:
        print("Для автоматического возврата нужен предыдущий релиз из current.", file=sys.stderr)


def upgrade(args):
    project, database, volume = args.project, args.database, args.volume
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("Некорректное имя Compose-проекта")
    env_file = Path(args.env_file).resolve()
    if not env_file.is_file():
        raise ValueError("Укажите существующий локальный env-файл")
    env = os.environ.copy()
    env["FACTSCOPE_PG_VOLUME"] = volume
    env["FACTSCOPE_MODE"] = "production"
    env["FACTSCOPE_APP_IMAGE"] = f"{project}-app" + (f":{args.release}" if args.release else "")

    def run(command, *, capture=False, **kwargs):
        return subprocess.run(command, cwd=ROOT, env=env, check=True,
                              text=capture, capture_output=capture, **kwargs)

    def inspect(container, template):
        return run(["docker", "inspect", "--format", template, container], capture=True).stdout.strip()

    container = f"{project}-db-1"
    if (inspect(container, '{{index .Config.Labels "com.docker.compose.project"}}') != project
            or inspect(container, '{{index .Config.Labels "com.docker.compose.service"}}') != "db"):
        raise ValueError("Найденный контейнер не принадлежит целевому проекту")
    validate_mount(json.loads(inspect(container, "{{json .Mounts}}")), volume)
    if inspect(container, "{{.State.Running}}") != "true":
        raise ValueError("Существующая БД остановлена. Запустите только её: docker start " + container)

    def revision():
        return run(["docker", "exec", container, "sh", "-ec",
                    'exec psql -X -w -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$1" '
                    '-c "SELECT version_num FROM alembic_version ORDER BY version_num"',
                    "revision", database], capture=True).stdout.strip()

    old_revision = revision()
    if not old_revision:
        raise ValueError("Исходная ревизия Alembic неизвестна")
    if args.password_from_db:
        # Explicit operator opt-in: reuse the credentials of this verified DB
        # only in the Compose subprocess environment, never in an env file.
        password = run(["docker", "exec", container, "sh", "-ec",
                        'printf %s "$POSTGRES_PASSWORD"'], capture=True).stdout
        if not password:
            raise ValueError("У существующего контейнера нет пароля PostgreSQL")
        env["POSTGRES_PASSWORD"] = password

    base_env_file = None
    if args.base_env_file:
        base_env_file = Path(args.base_env_file).resolve()
        if not base_env_file.is_file():
            raise ValueError("Базовый env-файл отсутствует")

    def compose_command(release):
        command = ["docker", "compose"]
        defaults = release / "deploy/live.env"
        if defaults.is_file():
            command += ["--env-file", str(defaults)]
        if base_env_file:
            command += ["--env-file", str(base_env_file)]
        command += ["--env-file", str(env_file), "-p", project, "-f", str(release / "docker-compose.yml")]
        if args.proxy:
            command += ["-f", str(release / "deploy/compose.live.yml")]
        return command

    compose = compose_command(ROOT)

    def dc(*command, capture=False, **kwargs):
        return run(compose + list(command), capture=capture, **kwargs)

    config = json.loads(dc("config", "--format", "json", capture=True).stdout)
    validate_config(config, project, database, volume, env["FACTSCOPE_APP_IMAGE"])
    api_env = config["services"]["api"]["environment"]
    api_key = api_env.get("FACTSCOPE_API_KEY", "")
    if api_env.get("FACTSCOPE_MODE") != "production" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", api_key):
        raise ValueError("Для рабочего API задайте FACTSCOPE_API_KEY из secrets.token_urlsafe(32)")
    if config["services"]["frontend"]["environment"].get("FACTSCOPE_API_KEY") != api_key:
        raise ValueError("Frontend должен использовать тот же ключ рабочего API")
    print(f"Проверен проект {project}: БД {database}, том {volume}", flush=True)

    previous_dc = None
    if args.previous_release:
        previous = Path(args.previous_release).resolve(strict=True)
        try:
            previous_image = inspect(f"{project}-api-1", "{{.Config.Image}}")
            if previous_image not in {f"{project}-app", f"{project}-app:{previous.name}"}:
                raise ValueError("Образ API отличается от релиза в current")
            running_image = inspect(f"{project}-api-1", "{{.Image}}")
            tagged_image = run(["docker", "image", "inspect", previous_image, "--format", "{{.Id}}"],
                               capture=True).stdout.strip()
            if running_image != tagged_image:
                raise ValueError("Тег предыдущего релиза отличается от запущенного образа API")
            image_heads = (
                "from alembic.config import Config; from alembic.script import ScriptDirectory; "
                "print(*sorted(ScriptDirectory.from_config(Config('alembic.ini')).get_heads()), sep='\\n')"
            )
            previous_revision = run(["docker", "run", "--rm", "--pull=never", "--network", "none",
                                     previous_image, "python", "-c", image_heads], capture=True).stdout.strip()
            if previous_revision != old_revision:
                raise ValueError("Ревизия предыдущего релиза отличается от ревизии БД")
        except (ValueError, subprocess.CalledProcessError):
            print("Возврат к current недоступен. Обновление продолжится с сохранением резервной копии.",
                  file=sys.stderr)
        else:
            previous_compose = compose_command(previous)
            previous_env = {**env, "FACTSCOPE_APP_IMAGE": previous_image}

            def previous_dc(*command):
                return subprocess.run(previous_compose + list(command), cwd=previous, env=previous_env, check=True)

    # Check the new image and mounts while the previous application is still up.
    if args.release:
        try:
            run(["docker", "image", "inspect", env["FACTSCOPE_APP_IMAGE"], "--format", "{{.Id}}"], capture=True)
        except subprocess.CalledProcessError:
            dc("build", "migrate")
    else:
        dc("build", "migrate")
    dc("run", "--rm", "--no-deps", "-T", "sources",
       "python", "-m", "backend.source_refresh", "--check-archive")
    if args.proxy:
        dc("run", "--rm", "--no-deps", "-T", "proxy",
           "caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
    probe = (
        "import json; from backend.database.connection import postgres_engine; "
        "e=postgres_engine(); c=e.connect(); "
        "c.exec_driver_sql('SET TRANSACTION READ ONLY'); "
        "r=c.exec_driver_sql(\"SELECT current_database() AS database, "
        "(SELECT count(*) FROM companies) AS companies, "
        "(SELECT count(*) FROM events) AS events, "
        "EXISTS (SELECT 1 FROM company_registry_snapshot) AS full_registry\"); "
        "print(json.dumps(dict(r.mappings().one()))); c.close()"
    )
    def probe_db():
        result = json.loads(dc("run", "--rm", "--no-deps", "-T", "migrate",
                               "python", "-c", probe, capture=True).stdout)
        if result["database"] != database or not result["full_registry"] or result["companies"] <= 0:
            raise ValueError("Не найден полный снимок реестра в целевой БД")
        return result

    before = probe_db()
    print(f"Подключение подтверждено: {before['companies']} компаний, {before['events']} событий", flush=True)

    def save_backup():
        backup = save_database_backup(run, container, project, database, ROOT / "backups")
        print(f"Резервная копия: {backup.name}", flush=True)

    running = backup_before_migration(dc, save_backup)
    recreated = False
    try:
        before = probe_db()
        dc("run", "--rm", "--no-deps", "-T", "migrate")
        recreated = True
        dc("up", "-d", "--no-deps", "--no-build", "--force-recreate", "--wait", "api", "frontend")
        address = dc("port", "api", "8000", capture=True).stdout.strip()
        if not address.startswith("127.0.0.1:"):
            raise ValueError("API должен быть опубликован только на loopback")
        opener = build_opener(ProxyHandler({}))

        def get(path):
            request = Request(f"http://{address}{path}", headers={"X-FactScope-Key": api_key})
            with opener.open(request, timeout=60) as response:
                return json.load(response)

        after = get("/api/stats")
        selection = get("/api/selection")
        if not isinstance(selection, list):
            raise ValueError("API вернул неверный формат ленты")
        validate_publication(before, after, len(selection),
                             len(get("/api/trigger-catalog")["rules"]), args.expected_rules)
        dc("up", "-d", "--no-deps", "--no-build", "--force-recreate", "--wait", "worker", "sources")
        try:
            get("/ready")
        except HTTPError as error:
            if error.code != 503:
                raise
            print("API доступен, но /ready сообщает о деградации. Проверьте очередь и состояние источников.",
                  file=sys.stderr)
        if args.proxy:
            dc("up", "-d", "--no-deps", "--wait", "proxy")
    except Exception:
        try:
            recover_application(dc, previous_dc, running, recreated=recreated,
                                same_revision=revision() == old_revision, proxy=args.proxy)
        except (subprocess.CalledProcessError, OSError):
            print("Автоматический возврат прежнего приложения прерван. Проверьте службы Compose.", file=sys.stderr)
        raise
    ui = dc("port", "frontend", "8501", capture=True).stdout.strip()
    print(f"Готово: http://{ui}/?page=feed · {after['companies']} компаний · "
          f"{after['events']} сохранённых событий · {after['visible_events']} в ленте")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=str(ROOT / ".env.live"))
    parser.add_argument("--base-env-file", help="Optional base settings; the target env-file takes precedence")
    parser.add_argument("--project", default="factscope-live")
    parser.add_argument("--database", default="factscope_live")
    parser.add_argument("--volume", default="factscope-live_pgdata")
    parser.add_argument("--expected-rules", type=int, default=74)
    parser.add_argument("--password-from-db", action="store_true")
    parser.add_argument("--proxy", action="store_true", help="Use the real-data Caddy overlay")
    parser.add_argument("--release", help="Tag the application image with the immutable release SHA")
    parser.add_argument("--previous-release", help="Path to the last successful release for same-schema recovery")
    args = parser.parse_args()
    if args.release is not None and not re.fullmatch(r"[a-f0-9]{40}", args.release):
        parser.error("--release must be a full Git SHA")
    if args.previous_release and not args.release:
        parser.error("--previous-release requires --release to keep the previous image tag intact")
    try:
        upgrade(args)
    except (ValueError, KeyError) as error:
        # Config parsing errors may embed raw data; only expose our diagnostics.
        print("Обновление остановлено: " + (str(error) if type(error) is ValueError else "неверная конфигурация"),
              file=sys.stderr)
        return 1
    except (subprocess.CalledProcessError, OSError):
        print("Обновление остановлено: команда Docker или проверка API не выполнена. "
              "Не удаляйте том; проверьте состояние сервисов и наличие резервной копии.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
