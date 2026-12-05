"""Run acceptance checks only against fresh, uniquely named Compose projects."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def run_checks(mode, directory):
    project = "factscope-test-" + uuid4().hex
    directory.chmod(0o755)  # The non-root container must traverse the read-only bind mount.
    manifest = directory / "empty.json"
    manifest.write_text("[]")
    manifest.chmod(0o644)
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
               TENDER_INPUT_DIR=str(directory), MSP_DATA_DIR=str(directory),
               FACTSCOPE_API_PORT="0", FACTSCOPE_UI_PORT="0")

    def dc(*args, second=False, override=None, settings=None, capture=False, check=True):
        name = project + ("-second" if second else "")
        options = ["docker", "compose", "--env-file", os.devnull, "-p", name,
                   "-f", str(ROOT / "docker-compose.yml")]
        if override is not None:
            options.extend(["-f", str(override)])
        return subprocess.run(options + list(args), cwd=ROOT, env={**env, **(settings or {})},
                              check=check, capture_output=capture, text=True)

    def address(service, port, second=False):
        return "http://" + dc("port", service, str(port), second=second, capture=True).stdout.strip()

    def get(url):
        with urlopen(url, timeout=5) as response:
            return json.load(response)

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
        dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend")
        if mode == "test":
            ids = dc("ps", "-a", "-q", "db", "migrate", "api", "worker", "frontend",
                     capture=True).stdout.split()
            containers = subprocess.run(["docker", "inspect", *ids], env=env,
                                        check=True, capture_output=True, text=True)
            services = {item["Config"]["Labels"]["com.docker.compose.service"]: item
                        for item in json.loads(containers.stdout)}
            db = services["db"]
            assert db["State"]["Health"]["Status"] == "healthy"
            assert services["migrate"]["State"]["Status"] == "exited"
            assert services["migrate"]["State"]["ExitCode"] == 0
            db_env = dict(item.split("=", 1) for item in db["Config"]["Env"])
            assert db_env["POSTGRES_PASSWORD"] == env["POSTGRES_PASSWORD"], "Пароль искажён в db"
            for service in ("migrate", "api", "worker"):
                app_env = dict(item.split("=", 1) for item in services[service]["Config"]["Env"])
                assert all(app_env[pg] == db_env[postgres] for pg, postgres in (
                    ("PGUSER", "POSTGRES_USER"), ("PGPASSWORD", "POSTGRES_PASSWORD"), ("PGDATABASE", "POSTGRES_DB"),
                )), f"Реквизиты {service} и db различаются"

            missing = dc("config", "--quiet", settings={"POSTGRES_PASSWORD": ""}, check=False, capture=True)
            assert missing.returncode and "POSTGRES_PASSWORD" in missing.stderr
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
            dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend")
            dc("run", "--rm", "--no-deps", "-T", "migrate")
        api = address("api", 8000)
        assert get(api + "/health") == {"status": "ok"}
        with urlopen(address("frontend", 8501) + "/_stcore/health", timeout=5) as response:
            assert response.read().strip() == b"ok"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = get(api + "/api/pipeline/status")
            if status and status["finished_at"]:
                assert not status["error"], status
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Worker не завершил контрольный проход")
        dc("stop", "worker")
        if mode == "test":
            dc("run", "--rm", "--no-deps", "-T", "-e", "FACTSCOPE_TEST_DB=1", "worker",
               "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests", "ml", "frontend", "collectors")
        for _ in range(2):
            dc("run", "--rm", "--no-deps", "-T", "worker", "python", "-m", "backend.registry_demo")
            events = get(api + "/events")
            assert len(events) == 1 and events[0]["inn"] == "6163219921"
            assert len(get(api + "/api/triggers")) == len(get(api + "/notifications")) == 1
        if mode == "test":
            projects.append(True)
            dc("up", "--build", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend", second=True)
            assert get(address("api", 8000, True) + "/events") == []
            assert address("frontend", 8501, True) != address("frontend", 8501)
            dc("restart", "db")
            dc("up", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend")
            assert get(address("api", 8000) + "/events") == events
            dc("down")
            dc("up", "--build", "-d", "--wait", "--wait-timeout", "150", "worker", "frontend")
            assert get(address("api", 8000) + "/events") == events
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
