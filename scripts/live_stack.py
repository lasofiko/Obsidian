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
from urllib.request import build_opener, ProxyHandler


ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = "/var/lib/postgresql/data"


def validate_mount(mounts, volume):
    data = [mount for mount in mounts if mount["Destination"] == DATA_PATH]
    if len(data) != 1 or data[0].get("Type") != "volume" or data[0].get("Name") != volume:
        raise ValueError("Контейнер PostgreSQL не использует ожидаемый существующий том")


def validate_config(config, project, database, volume):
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
    for service in ("api", "worker", "migrate", "frontend"):
        if services[service]["image"] != f"{project}-app":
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
    if after["events"] != before["events"] or selection_count != after["events"]:
        raise ValueError("Сохранённые события не совпадают с выдачей API")
    if rules != expected_rules:
        raise ValueError("API использует неактуальный каталог триггеров")


def backup_before_migration(dc, backup):
    services = ("worker", "api", "frontend", "sources")
    running = dc("ps", "--status", "running", "--services", *services, capture=True).stdout.split()
    try:
        if running:
            dc("stop", *running)
        return backup()
    except Exception:
        if running:
            try:
                # Resume the same containers. A new image may already have the project tag.
                dc("start", *running)
            except (subprocess.CalledProcessError, OSError):
                print("Не удалось запустить прежние сервисы после сбоя резервного копирования.", file=sys.stderr)
        raise


def upgrade(args):
    project, database, volume = args.project, args.database, args.volume
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("Некорректное имя Compose-проекта")
    env_file = Path(args.env_file).resolve()
    if not env_file.is_file():
        raise ValueError("Укажите существующий локальный env-файл")
    env = os.environ.copy()
    env["FACTSCOPE_PG_VOLUME"] = volume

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
    if args.password_from_db:
        # Explicit operator opt-in: reuse the credentials of this verified DB
        # only in the Compose subprocess environment, never in an env file.
        password = run(["docker", "exec", container, "sh", "-ec",
                        'printf %s "$POSTGRES_PASSWORD"'], capture=True).stdout
        if not password:
            raise ValueError("У существующего контейнера нет пароля PostgreSQL")
        env["POSTGRES_PASSWORD"] = password

    compose = ["docker", "compose"]
    if args.base_env_file:
        base_env_file = Path(args.base_env_file).resolve()
        if not base_env_file.is_file():
            raise ValueError("Базовый env-файл отсутствует")
        compose += ["--env-file", str(base_env_file)]
    compose += ["--env-file", str(env_file), "-p", project,
               "-f", str(ROOT / "docker-compose.yml")]
    if args.proxy:
        compose += ["-f", str(ROOT / "deploy/compose.live.yml")]

    def dc(*command, capture=False, **kwargs):
        return run(compose + list(command), capture=capture, **kwargs)

    config = json.loads(dc("config", "--format", "json", capture=True).stdout)
    validate_config(config, project, database, volume)
    print(f"Проверен проект {project}: БД {database}, том {volume}", flush=True)

    # Check the new image and mounts while the previous application is still up.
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
        counts = probe_db()
        backup_dir = ROOT / "backups"
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=f"{project}.", dir=backup_dir, delete=False) as file:
            backup = Path(file.name)
            run(["docker", "exec", "-i", container, "sh", "-ec",
                 'exec pg_dump -U "$POSTGRES_USER" -d "$1" -Fc', "backup", database], stdout=file)
        with backup.open("rb") as file:
            toc = run(["docker", "exec", "-i", container, "pg_restore", "-l"], capture=True, stdin=file).stdout
        if f"dbname: {database}" not in toc or not all(f"TABLE DATA public {t} " in toc
                                                       for t in ("companies", "events", "raw_records", "triggers")):
            raise ValueError("Резервная копия не содержит ожидаемую БД и таблицы")
        backup.rename(backup.with_suffix(backup.suffix + ".dump"))
        print(f"Резервная копия: {backup.name}.dump", flush=True)
        return counts

    before = backup_before_migration(dc, save_backup)

    # Run migration explicitly; --no-deps prevents any change to the DB
    # container. Likewise start only the newly built application services.
    dc("run", "--rm", "--no-deps", "-T", "migrate")
    dc("up", "-d", "--no-deps", "--force-recreate", "--wait", "api", "frontend")
    address = dc("port", "api", "8000", capture=True).stdout.strip()
    if not address.startswith("127.0.0.1:"):
        raise ValueError("API должен быть опубликован только на loopback")
    opener = build_opener(ProxyHandler({}))

    def get(path):
        with opener.open(f"http://{address}{path}", timeout=60) as response:
            return json.load(response)

    after = get("/api/stats")
    validate_publication(before, after, len(get("/api/selection")),
                         len(get("/api/trigger-catalog")["rules"]), args.expected_rules)
    dc("up", "-d", "--no-deps", "--force-recreate", "--wait", "worker")
    dc("up", "-d", "--no-deps", "--force-recreate", "--wait", "sources")
    if args.proxy:
        dc("up", "-d", "--no-deps", "--wait", "proxy")
    ui = dc("port", "frontend", "8501", capture=True).stdout.strip()
    print(f"Готово: http://{ui}/?page=feed · {after['companies']} компаний · {after['events']} событий")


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
    args = parser.parse_args()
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
