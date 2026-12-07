"""Run acceptance checks only against fresh, uniquely named Compose projects."""
from base64 import b64encode
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPSHandler, ProxyHandler, Request
from uuid import uuid4

from live_stack import save_database_backup
from rehearse_restore import rehearse

ROOT = Path(__file__).resolve().parents[1]


def run_checks(mode, directory):
    project = "factscope-test-" + uuid4().hex
    volume = project + "-database"
    directory.chmod(0o755)  # The non-root container must traverse the read-only bind mount.
    manifest = directory / "empty.json"
    manifest.write_text("[]")
    manifest.chmod(0o644)
    second_directory = directory / "second"
    second_directory.mkdir(mode=0o755)
    failure = directory / "migration-failure.yml"
    failure.write_text("services:\n  migrate:\n    command: [alembic, upgrade, missing_test_revision]\n")
    fast_health = directory / "fast-health.yml"
    fast_health.write_text(
        "services:\n  db:\n    healthcheck:\n      interval: 1s\n      retries: 3\n      start_period: 0s\n"
    )
    # Ignore the operator's .env, database settings, LLM keys, and input mounts.
    env = {k: v for k, v in os.environ.items()
           if k in {"HOME", "PATH", "TMPDIR", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR"}
           or k.startswith(("DOCKER_", "BUILDX_"))}
    env.update(POSTGRES_DB="factscope_test", POSTGRES_USER="factscope_test",
               POSTGRES_PASSWORD=uuid4().hex + "$literal # ' \" \\ : ? @",
               TENDER_PROTOCOLS_FILE="/app/tender-input/empty.json", SECTOR_RADAR_ENABLED="0",
               TENDER_SOURCE="manifest", TENDER_LOCAL_ONLY="1", NEWS_ARCHIVE_AUTO="0",
               NEWS_COLLECTION_INTERVAL_SECONDS="0", VACANCY_COLLECTION_INTERVAL_SECONDS="0",
               NEWS_PARSE_INTERVAL_SECONDS="0", NEWS_VERIFY_INTERVAL_SECONDS="0",
               SOURCE_ARCHIVE_UID=str(os.getuid()), SOURCE_ARCHIVE_GID=str(os.getgid()),
               TENDER_INPUT_DIR=str(directory), MSP_DATA_DIR=str(directory),
               FACTSCOPE_API_PORT="0", FACTSCOPE_UI_PORT="0")
    opener = build_opener(ProxyHandler({}))
    second_api_key = token_urlsafe(32)
    proxy_password = "ci-proxy-fixture"
    # Bcrypt hash of the disposable test password above, never used by a deployed site.
    proxy_password_hash = "$2y$05$Z6nq5RwGLYJrayzMyQblSOt1uDnfTzvRk4K2xyudELQXpZGhk3bY."

    def dc(*args, second=False, override=None, settings=None, capture=False, check=True):
        name = project + ("-second" if second else "")
        options = ["docker", "compose", "--env-file", os.devnull, "-p", name,
                   "-f", str(ROOT / "docker-compose.yml")]
        if second:
            options.extend(["-f", str(ROOT / "deploy/compose.live.yml")])
        if override is not None:
            options.extend(["-f", str(override)])
        project_env = dict(
            TENDER_INPUT_DIR=str(second_directory), MSP_DATA_DIR=str(second_directory),
            TENDER_PROTOCOLS_FILE="/app/tender-input/unavailable.json", POLL_INTERVAL_SECONDS="2",
            POSTGRES_DB="factscope_stack_ci", FACTSCOPE_API_KEY=second_api_key,
            FACTSCOPE_HTTP_PORT="0", FACTSCOPE_HTTPS_PORT="0", FACTSCOPE_LIVE_SITE_ADDRESS="localhost",
            FACTSCOPE_UI_AUTH_HASH=proxy_password_hash,
        ) if second else {"FACTSCOPE_PG_VOLUME": volume}
        return subprocess.run(options + list(args), cwd=ROOT, env={**env, **project_env, **(settings or {})},
                              check=check, capture_output=capture, text=True)

    def address(service, port, second=False):
        return "http://" + dc("port", service, str(port), second=second, capture=True).stdout.strip()

    def get(url, headers=None):
        with opener.open(Request(url, headers=headers or {}), timeout=10) as response:
            return json.load(response)

    def wait_for(check, message, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if result := check():
                    return result
            except URLError:
                pass
            time.sleep(0.5)
        raise RuntimeError(message)

    def streamlit_health(address):
        with opener.open(address + "/_stcore/health", timeout=5) as response:
            return response.read().strip() == b"ok"

    projects = [False]
    try:
        dc("build", "migrate")
        if mode == "test":
            result = dc("up", "-d", "frontend", "worker", override=failure, check=False)
            assert result.returncode != 0, "Стенд запустился при ошибке миграции"
            failed = dc("ps", "-a", "--status", "exited", "--format", "{{.ExitCode}}",
                        "migrate", capture=True).stdout.strip()
            assert failed.isdigit() and int(failed) != 0, "Ожидалась ошибка Alembic"
            assert not dc("ps", "--status", "running", "-q", "api", "worker", "frontend",
                          capture=True).stdout.strip(), "Сервисы обошли ошибку миграции"
        dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", "sources")
        if mode == "test":
            ids = dc("ps", "-a", "-q", "db", "migrate", "api", "worker", "frontend", "sources",
                     capture=True).stdout.split()
            containers = subprocess.run(["docker", "inspect", *ids], env=env,
                                        check=True, capture_output=True, text=True)
            services = {item["Config"]["Labels"]["com.docker.compose.service"]: item
                        for item in json.loads(containers.stdout)}
            db = services["db"]
            assert db["State"]["Health"]["Status"] == "healthy"
            db_data, = [mount for mount in db["Mounts"] if mount["Destination"] == "/var/lib/postgresql/data"]
            assert db_data["Name"] == volume
            assert services["migrate"]["State"]["Status"] == "exited"
            assert services["migrate"]["State"]["ExitCode"] == 0
            for name in ("api", "frontend", "worker", "sources"):
                assert services[name]["State"]["Health"]["Status"] == "healthy", name
            source_env = dict(item.split("=", 1) for item in services["sources"]["Config"]["Env"])
            assert not any(key in source_env for key in ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD"))
            # Only the fresh source archive is writable; the worker reads it.
            dc("exec", "-T", "sources", "python", "-c",
               "from pathlib import Path; Path('/app/signal-input/ci-marker').write_text('archive-isolated')")
            dc("exec", "-T", "worker", "python", "-c",
               "from pathlib import Path; assert Path('/app/signal-input/ci-marker').read_text()=='archive-isolated'")
            db_env = dict(item.split("=", 1) for item in db["Config"]["Env"])
            assert db_env["POSTGRES_PASSWORD"] == env["POSTGRES_PASSWORD"], "Пароль искажён в db"
            for service in ("migrate", "api", "worker"):
                app_env = dict(item.split("=", 1) for item in services[service]["Config"]["Env"])
                assert all(app_env[pg] == db_env[postgres] for pg, postgres in (
                    ("PGUSER", "POSTGRES_USER"), ("PGPASSWORD", "POSTGRES_PASSWORD"), ("PGDATABASE", "POSTGRES_DB"),
                )), f"Реквизиты {service} и db различаются"

            missing = dc("config", "--quiet", settings={"POSTGRES_PASSWORD": ""}, check=False, capture=True)
            assert missing.returncode and "POSTGRES_PASSWORD" in missing.stderr
            missing_archive = directory / "missing-test-archive"
            result = dc("run", "--rm", "--no-deps", "-T", "sources",
                        "python", "-m", "backend.source_refresh", "--check-archive",
                        settings={"MSP_DATA_DIR": str(missing_archive)}, check=False, capture=True)
            assert result.returncode and missing_archive.name in result.stderr, result.stderr
            assert not missing_archive.exists()
            dc("stop", "frontend", "api", "worker")
            for key, value, variable, diagnostic in (
                ("POSTGRES_PASSWORD", uuid4().hex, "PGPASSWORD", "Отказ парольной авторизации"),
                ("POSTGRES_DB", "missing_test_db", "PGDATABASE", "Целевая БД отсутствует"),
            ):
                settings = {key: value}
                result = dc("up", "-d", "--wait", "--wait-timeout", "25", "db",
                            settings=settings, override=fast_health, check=False)
                assert result.returncode, "PostgreSQL прошёл healthcheck с неверной конфигурацией"
                health = dc("ps", "--format", "{{.Health}}", "db", settings=settings, capture=True)
                assert health.stdout.strip() == "unhealthy", health.stdout
                result = dc("run", "--rm", "--no-deps", "-T", "-e", variable, "migrate",
                            settings={**settings, variable: value}, check=False, capture=True)
                assert result.returncode and diagnostic in result.stderr, diagnostic
            dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", "sources")
            dc("run", "--rm", "--no-deps", "-T", "migrate")
        api = address("api", 8000)
        assert get(api + "/health") == {"status": "ok"}
        assert streamlit_health(address("frontend", 8501))

        def finished_run():
            status = get(api + "/api/pipeline/status")
            return status if status and status["finished_at"] else None

        status = wait_for(finished_run, "Worker не завершил контрольный проход")
        assert not status["error"], status
        dc("stop", "worker")
        if mode == "test":
            dc("run", "--rm", "--no-deps", "-T", "-e", "FACTSCOPE_TEST_DB=1",
               "-e", "TENDER_LOCAL_ONLY=0", "worker",
               "python", "-m", "pytest", "-q", "-ra", "--require-all-tests", "-p", "no:cacheprovider",
               "tests", "ml", "frontend", "collectors")
        for _ in range(2):
            dc("run", "--rm", "--no-deps", "-T", "worker", "python", "-m", "backend.registry_demo")
            events = get(api + "/events")
            assert len(events) == 1 and events[0]["inn"] == "6163219921"
            notifications = get(api + "/notifications")
            assert len(get(api + "/api/triggers")) == len(notifications) == 1
            assert len(get(api + "/api/trigger-catalog")["rules"]) == 74
            selection = get(api + "/api/selection")
            assert get(api + "/api/stats")["visible_events"] == len(selection)
            assert len(selection) == 1 and selection[0]["event_id"] == events[0]["event_id"]
        if os.getenv("FACTSCOPE_REHEARSE_RESTORE") == "1":
            db_id = dc("ps", "-q", "db", capture=True).stdout.strip()

            def backup_command(command, *, capture=False, **kwargs):
                return subprocess.run(command, env=env, check=True, capture_output=capture, text=capture, **kwargs)

            dump = save_database_backup(backup_command, db_id, project, env["POSTGRES_DB"], directory / "backups")
            restored = rehearse(dump, "postgres:16-alpine", env=env)
            assert restored["companies"] == get(api + "/api/stats")["companies"]
            assert restored["raw_records"] >= 1 and restored["events"] == restored["triggers"] == 1
            print(f"Изолированное восстановление PostgreSQL: {restored}", flush=True)
        # Exercise the actual container-to-container API URL used by Streamlit.
        dc("exec", "-T", "frontend", "python", "-c",
           "from frontend.data_provider import load_events; rows=load_events('api', {}); "
           "assert len(rows)==1 and rows[0]['inn']=='6163219921'")
        if mode == "test":
            company = get(api + "/api/companies/6163219921")
            projects.append(True)
            dc("up", "--build", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", "sources", second=True)
            second_api = address("api", 8000, True)

            def second_get(path):
                return get(second_api + path, {"X-FactScope-Key": second_api_key})

            try:
                get(second_api + "/events")
            except HTTPError as exc:
                assert exc.code == 401
            else:
                raise AssertionError("Рабочий API ответил без ключа сервиса")
            assert second_get("/events") == []
            assert address("frontend", 8501, True) != address("frontend", 8501)
            dc("exec", "-T", "sources", "python", "-c",
               "from pathlib import Path; assert not Path('/app/signal-input/ci-marker').exists()", second=True)

            # Seed the inbox only; the scheduled worker must publish via its normal ML path.
            dc("exec", "-T", "worker", "python", "-c", """
from datetime import datetime
from zoneinfo import ZoneInfo

from backend.models.contracts import RawDocument
from backend.processing import ingest
from backend.repositories.registry import import_companies
from ml.test_extractor import INN, RAD_TEXT
from shared.contracts import Company

import_companies([Company(inn=INN, name="ООО «ТМ»", as_of="2026-11-10")], control_dataset=True)
today = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y")
ingest(RawDocument(document_id="ci-rad", text=RAD_TEXT.replace("04.12.2026", today),
                   source={"name": "РАД", "url": "https://tender.lot-online.ru/test"}))
""", second=True)
            card, = wait_for(lambda: second_get("/events"), "Worker не опубликовал протокол РАД")
            assert card["inn"] == "7700000009"
            assert card["triggers"][0]["rule_id"] == "tender_winner_credit"
            recommendation, = wait_for(
                lambda: second_get("/api/recommendations")["items"],
                "Рекомендательная лента не получила опубликованное событие",
            )
            assert recommendation["id"] == card["event_id"] and recommendation["score"] > 0
            detail = second_get("/api/recommendations/" + recommendation["id"])
            assert detail["company"]["inn"] == "7700000009" and detail["events"][0]["evidence"]
            wait_for(lambda: any(source["job_id"] == "tenders" and source["state"] == "failed"
                                 for source in second_get("/api/pipeline/status")["sources"]),
                     "Сборщик не записал ошибку недоступного источника")
            dc("exec", "-T", "frontend", "python", "-c", """
import sys

from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

page = AppTest.from_file("frontend/app.py", default_timeout=20)
page.query_params["page"] = "feed"
page.query_params["selected"] = f"event:{sys.argv[1]}"
page.run()
assert not page.exception and not page.error, (page.exception, page.error)
markup = BeautifulSoup("".join(entry.value for entry in page.html), "html.parser")
assert any("ИНН 7700000009" in entry.get_text() for entry in markup.select(".v5-card-meta"))
page.segmented_control(key="studio_view_mode").set_value("Компактный список").run()
assert not page.exception and not page.error, (page.exception, page.error)
assert page.session_state["studio_selected"] == f"event:{sys.argv[1]}"
assert any(entry.value == "7700000009" for entry in page.code)
recommended = AppTest.from_file("frontend/app.py", default_timeout=20).run()
assert not recommended.exception and not recommended.error
markup = BeautifulSoup("".join(entry.value for entry in recommended.html), "html.parser")
assert any(entry.get_text() == sys.argv[2] for entry in markup.select(".v5-card-title"))
recommended.session_state["rec_company_7700000009"] = True
recommended.run()
assert not recommended.exception and any(entry.value == "7700000009" for entry in recommended.code)
assert any("Найти контакты" == button.label for button in recommended.button)
""", card["event_id"], recommendation["company_name"], second=True)
            dc("run", "--rm", "--no-deps", "-T", "proxy", "caddy", "validate",
               "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile", second=True)
            dc("up", "-d", "--no-deps", "proxy", second=True)
            proxy_port = dc("port", "proxy", "443", second=True, capture=True).stdout.strip().rsplit(":", 1)[1]
            proxy_health = f"https://localhost:{proxy_port}/_stcore/health"

            def proxy_ready():
                root = dc("exec", "-T", "proxy", "cat", "/data/caddy/pki/authorities/local/root.crt",
                          second=True, capture=True, check=False)
                if root.returncode:
                    return False
                tls = ssl.create_default_context(cadata=root.stdout)
                https = build_opener(ProxyHandler({}), HTTPSHandler(context=tls))
                try:
                    https.open(proxy_health, timeout=5).close()
                except HTTPError as exc:
                    assert exc.code == 401
                else:
                    raise AssertionError("Рабочий интерфейс ответил без аутентификации")
                credentials = b64encode(f"factscope:{proxy_password}".encode()).decode("ascii")
                with https.open(Request(proxy_health, headers={"Authorization": f"Basic {credentials}"}), timeout=5) as response:
                    return response.read().strip() == b"ok"

            wait_for(proxy_ready, "Caddy не передал ответ Streamlit по HTTPS")

            dc("restart", "db")
            dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", "sources")
            assert get(address("api", 8000) + "/events") == events
            dc("down")
            dc("up", "--build", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", "sources")
            restarted_api = address("api", 8000)
            assert get(restarted_api + "/events") == events
            assert get(restarted_api + "/api/selection") == selection
            assert get(restarted_api + "/api/companies/6163219921") == company
            assert get(restarted_api + "/notifications") == notifications
            dc("exec", "-T", "sources", "python", "-c",
               "from pathlib import Path; assert Path('/app/signal-input/ci-marker').read_text()=='archive-isolated'")
        print("DEV-01: одна карточка, один триггер, одно уведомление после двух проходов.")
    except (Exception, KeyboardInterrupt):
        for second in projects:
            dc("ps", "-a", second=second, check=False)
            dc("logs", "--tail", "50", second=second, check=False)
        raise
    finally:
        for second in reversed(projects):
            dc("down", "--volumes", second=second, check=False)
            # The tag belongs to this generated project. Keep shared layers cached.
            subprocess.run(["docker", "image", "rm", project + ("-second" if second else "") + "-app"],
                           env=env, check=False)


if __name__ == "__main__":
    mode = sys.argv[1:] or ["test"]
    if mode not in (["test"], ["demo"]):
        sys.exit("Usage: python3 scripts/check-stack.py [test|demo]")
    if subprocess.run(["docker", "info", "--format", "{{.Architecture}}"]).returncode:
        sys.exit("Для проверки нужен доступ к Docker Engine.")
    with TemporaryDirectory(prefix="factscope-test-") as tmp:
        run_checks(mode[0], Path(tmp))
