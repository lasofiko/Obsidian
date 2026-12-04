"""Доступ Matcher к записям загруженного реестра МСП."""
from ml.entity_resolver import RegistryCompany

from backend.repositories.registry import get_company_by_inn, companies_by_match_key


def _record(company):
    codes = list(company.additional_okveds)
    if company.main_okved:
        codes.append(company.main_okved)
    return RegistryCompany(inn=company.inn, name=company.name,
                           region=company.region, okved=tuple(codes))


class PostgresRegistry:
    def by_inn(self, inn):
        company = get_company_by_inn(inn)
        return _record(company) if company else None

    def by_name(self, normalized_name):
        return [_record(company) for company in companies_by_match_key(normalized_name)]
