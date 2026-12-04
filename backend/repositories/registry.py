"""Поиск в реестре и загрузка записей одной транзакцией на пакет."""
from itertools import islice
from unicodedata import normalize

from sqlalchemy import create_engine, text

from ml.entity_resolver import company_name_key
from shared.contracts import Company

engine = create_engine("postgresql+psycopg://", pool_pre_ping=True, connect_args={"connect_timeout": 5})


def normalized(name):
    return " ".join(normalize("NFKC", name).casefold().split())


def import_companies(records, batch_size=1000):
    if batch_size < 1:
        raise ValueError("batch_size должен быть положительным")
    records = iter(records)
    while batch := list(islice(records, batch_size)):
        with engine.begin() as conn:
            for record in batch:
                company = Company.model_validate(record)
                company.normalized_name = normalized(company.normalized_name or company.name)
                row = conn.execute(text("""
                    INSERT INTO companies (inn, normalized_name, match_key, region, as_of, payload)
                    VALUES (:inn, :name, :match_key, :region, :as_of, CAST(:payload AS jsonb))
                    ON CONFLICT (inn) DO UPDATE SET normalized_name=excluded.normalized_name,
                        match_key=excluded.match_key, region=excluded.region, as_of=excluded.as_of, payload=excluded.payload
                    WHERE companies.as_of <= excluded.as_of RETURNING inn
                """), dict(inn=company.inn, name=company.normalized_name, region=company.region,
                           match_key=company_name_key(company.name), as_of=company.as_of, payload=company.model_dump_json())).first()
                if row is None:
                    continue
                conn.execute(text("DELETE FROM company_okveds WHERE inn=:inn"), {"inn": company.inn})
                codes = set(company.additional_okveds)
                if company.main_okved:
                    codes.add(company.main_okved)
                if codes:
                    conn.execute(text("INSERT INTO company_okveds VALUES (:inn,:code,:main)"),
                                 [dict(inn=company.inn, code=c, main=c == company.main_okved) for c in codes])


def _search(**filters):
    clauses = {"inn": "inn=:inn", "name": "normalized_name=:name", "region": "region=:region",
               "match_key": "match_key=:match_key",
               "okved": "inn IN (SELECT inn FROM company_okveds WHERE okved=:okved)"}
    conditions = [clauses[key] for key, value in filters.items() if value is not None]
    query = "SELECT payload FROM companies WHERE " + " AND ".join(conditions) + " ORDER BY inn"
    with engine.connect() as conn:
        return [Company.model_validate(row) for row in conn.execute(text(query), filters).scalars()]


def get_company_by_inn(inn):
    rows = _search(inn=inn)
    return rows[0] if rows else None


def find_companies_by_name(name, region=None):
    return get_company_candidates(name, region)


def get_company_candidates(name, region=None, okved=None):
    return _search(name=normalized(name), region=region, okved=okved)


def find_companies_by_okved(okved):
    return _search(okved=okved)


def companies_by_match_key(key):
    return _search(match_key=key)
