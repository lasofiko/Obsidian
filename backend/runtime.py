"""Deployment mode and isolation rules for synthetic data."""

import os
import re

from sqlalchemy import text

DEMO_DATABASE = "factscope_demo"
TEST_DATABASE = "factscope_test"
SERVICE_KEY_HEADER = "X-FactScope-Key"
SERVICE_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def runtime_mode():
    mode = os.getenv("FACTSCOPE_MODE", "local")
    if mode not in {"local", "demo", "production"}:
        raise RuntimeError("FACTSCOPE_MODE должен быть local, demo или production")
    return mode


def api_settings():
    mode = runtime_mode()
    database = os.getenv("PGDATABASE")
    if mode == "demo" and database != DEMO_DATABASE:
        raise RuntimeError("Режим demo требует PGDATABASE=factscope_demo")
    if mode == "production" and (not database or database == TEST_DATABASE):
        raise RuntimeError("Режим production требует рабочую БД в PGDATABASE")
    key = os.getenv("FACTSCOPE_API_KEY", "")
    if mode == "production" and not SERVICE_KEY_PATTERN.fullmatch(key):
        raise RuntimeError("Режим production требует FACTSCOPE_API_KEY из secrets.token_urlsafe(32)")
    return mode, key


def require_demo_mode():
    if runtime_mode() != "demo":
        raise RuntimeError("Импорт демонстрационных данных требует FACTSCOPE_MODE=demo")


def require_control_database(conn):
    mode = runtime_mode()
    database = conn.scalar(text("SELECT current_database()"))
    if not ((mode == "local" and database == TEST_DATABASE) or (mode == "demo" and database == DEMO_DATABASE)):
        raise RuntimeError("Контрольный вход требует отдельную БД factscope_test или режим demo с БД factscope_demo")
    if conn.scalar(text("SELECT EXISTS (SELECT FROM company_registry_snapshot)")):
        raise RuntimeError("Контрольный вход недоступен в БД с полным снимком реестра")
