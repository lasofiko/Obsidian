"""Доступ к локальному снимку реестра МСП через интерфейс сборщика."""

import sqlite3
from collections.abc import Callable
from typing import TypeVar

from collectors import fns
from ml.entity_resolver import RegistryCompany

T = TypeVar("T")


def _read(search: Callable[[str], T], query: str) -> T:
    try:
        return search(query)
    except (sqlite3.Error, RuntimeError) as exc:
        raise OSError("Ошибка чтения снимка реестра МСП") from exc


def _adapt(company: fns.Company) -> RegistryCompany:
    name = company.name or company.short_name or ""
    aliases = (company.short_name,) if company.short_name and company.short_name != name else ()
    return RegistryCompany(
        inn=company.inn, name=name, region=company.region_name, region_code=company.region_code,
        okved=tuple(filter(None, (company.primary_okved, *company.additional_okved))), aliases=aliases,
    )


class FnsRegistry:
    def by_inn(self, inn: str) -> RegistryCompany | None:
        company = _read(fns.lookup_company, inn)
        return _adapt(company) if company else None

    def by_name(self, normalized_name: str) -> list[RegistryCompany]:
        return [_adapt(company) for company in _read(fns.find_companies_by_name, normalized_name)]
