"""SQLAlchemy connections use libpq environment variables."""

from os import environ

from sqlalchemy import create_engine

POSTGRES_DIALECT = "postgresql+psycopg://"


def postgres_engine(**options):
    return create_engine(
        POSTGRES_DIALECT,
        hide_parameters=True,
        connect_args={"connect_timeout": environ.get("PGCONNECT_TIMEOUT", "5")},
        **options,
    )
