"""Compose startup: connect, apply migrations, and verify the resulting revision."""

import os
import sys

from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

from backend.database.connection import postgres_engine

PROJECT_SETTINGS = ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")


def connection_failure(error):
    original = error.orig if isinstance(error, DBAPIError) else error
    sqlstate = getattr(original, "sqlstate", None)
    # libpq can report a startup failure without exposing the server's SQLSTATE.
    message = str(original).lower()
    if sqlstate == "3D000" or ("database " in message and "does not exist" in message):
        return "Целевая БД отсутствует. Сверьте POSTGRES_DB с базами сохранённого тома."
    if "role " in message and "does not exist" in message:
        return "Роль PostgreSQL отсутствует. Сверьте POSTGRES_USER с ролями сохранённого тома."
    if sqlstate == "28P01" or "password authentication failed" in message:
        return (
            "Отказ парольной авторизации. Проверьте пароль и существование роли в сохранённом томе. "
            "Инструкция по восстановлению находится в README."
        )
    if "require_auth" in message or "no pg_hba.conf entry" in message or sqlstate == "28000":
        return "PostgreSQL отклонил метод авторизации. Проверьте правила pg_hba.conf для сети Compose."
    if sqlstate == "42501" or "permission denied for database" in message:
        return "Роли запрещён доступ к БД. Проверьте право CONNECT в целевой базе."
    if "invalid integer value" in message or "invalid port number" in message:
        return "Некорректные параметры libpq. Проверьте PGPORT и PGCONNECT_TIMEOUT."
    return "Подключение к PostgreSQL не установлено. Проверьте параметры libpq, DNS и журналы db."


def main():
    missing = [name for name in PROJECT_SETTINGS if not os.getenv(name)]
    if missing:
        print("Не заданы переменные подключения: " + ", ".join(missing), file=sys.stderr)
        return 1

    stage = "Подключение к PostgreSQL"
    engine = postgres_engine()
    try:
        with engine.connect() as connection:
            config = Config("alembic.ini", attributes={"connection": connection})
            stage = "Применение миграций Alembic"
            with connection.begin():
                # Serialize upgrades of the same PostgreSQL database.
                connection.exec_driver_sql("SELECT pg_advisory_xact_lock(6247982)")
                command.upgrade(config, "head")
                stage = "Проверка ревизии после миграций"
                command.current(config, check_heads=True)
    except Exception as error:
        if stage == "Подключение к PostgreSQL":
            print(connection_failure(error), file=sys.stderr)
        else:
            original = error.orig if isinstance(error, DBAPIError) else error
            sqlstate = getattr(original, "sqlstate", None)
            detail = f"SQLSTATE {sqlstate}" if sqlstate else type(error).__name__
            print(f"{stage}: {detail}. Сверьте ревизии и права роли на схему. См. README.", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
