"""Сопоставление компании с локальным реестром МСП."""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

CompanyLookup = Callable[[str], str | None]
INN_ORGANISATION = (2, 4, 10, 3, 5, 9, 4, 6, 8)
INN_PERSON_FIRST = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
INN_PERSON_SECOND = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
LEGAL_FORMS = (
    ("общество с ограниченной ответственностью", "ооо"),
    ("публичное акционерное общество", "пао"),
    ("открытое акционерное общество", "оао"),
    ("закрытое акционерное общество", "зао"),
    ("акционерное общество", "ао"),
    ("индивидуальный предприниматель", "ип"),
)


def is_valid_inn(inn: str) -> bool:
    if len(inn) not in (10, 12) or not inn.isascii() or not inn.isdecimal() or inn.startswith("00"):
        return False

    def check(last: int, weights: tuple[int, ...]) -> bool:
        total = sum(int(digit) * weight for digit, weight in zip(inn[:last], weights, strict=True))
        return total % 11 % 10 == int(inn[last])

    if len(inn) == 10:
        return check(9, INN_ORGANISATION)
    return check(10, INN_PERSON_FIRST) and check(11, INN_PERSON_SECOND)


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(value.split())


def normalize_company(value: str) -> str:
    value = normalize_text(value)
    for full, short in LEGAL_FORMS:
        value = re.sub(rf"\b{full}\b", short, value)
    return value


def company_name_key(value: str) -> str:
    value = re.sub(r'[«»"„“”]', '', normalize_company(value))
    return " ".join(re.sub(r"\s*[-–]\s*", "-", value).split())


def region_key(value: str) -> str:
    value = re.sub(r"^(?:г\.|город)\s+", "", normalize_text(value))
    return re.sub(r"\bобл\.?$", "область", value)


@dataclass(frozen=True)
class RegistryCompany:
    inn: str
    name: str
    region: str | None = None
    region_code: str | None = None
    okved: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    is_msp: bool = True

    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


class CompanyRegistry(Protocol):
    def by_inn(self, inn: str) -> RegistryCompany | None: ...

    def by_name(self, normalized_name: str) -> Iterable[RegistryCompany]: ...


class RegistryIndex:
    """Индекс для уже загруженных локальных записей, подходит для проверки без БД."""

    def __init__(self, companies: Iterable[RegistryCompany]):
        self._by_inn: dict[str, RegistryCompany] = {}
        self._by_name: dict[str, dict[str, RegistryCompany]] = defaultdict(dict)
        for company in companies:
            previous = self._by_inn.get(company.inn)
            if previous is not None and previous != company:
                raise ValueError("Противоречивые записи реестра об одном ИНН")
            self._by_inn[company.inn] = company
            for name in company.names():
                self._by_name[company_name_key(name)][company.inn] = company

    def by_inn(self, inn: str) -> RegistryCompany | None:
        return self._by_inn.get(inn)

    def by_name(self, normalized_name: str) -> Iterable[RegistryCompany]:
        return self._by_name.get(normalized_name, {}).values()


@dataclass(frozen=True)
class CompanyQuery:
    name: str
    inn: str | None = None
    region: str | None = None
    okved: str | None = None
    registered_name: str | None = None

    def matches(self, company: RegistryCompany, *, require_metadata: bool) -> bool:
        names = {company_name_key(self.name)}
        if self.inn and self.registered_name:
            names.add(company_name_key(self.registered_name))
        if names.isdisjoint(company_name_key(name) for name in company.names()):
            return False
        regions = {region_key(value) for value in (company.region, company.region_code) if value}
        if self.region and (regions or require_metadata) and region_key(self.region) not in regions:
            return False
        if self.okved and (company.okved or require_metadata) and self.okved not in company.okved:
            return False
        return True


def resolve_company(
    query: CompanyQuery, *, registry: CompanyRegistry | None = None, lookup: CompanyLookup | None = None,
    raise_on_dependency_error: bool = False,
) -> tuple[RegistryCompany | None, str]:
    if query.inn and not is_valid_inn(query.inn):
        return None, "ИНН не прошёл проверку контрольных цифр"
    if registry is None and (lookup is None or not query.inn):
        return None, "Локальный поиск компании по реквизитам не подключён"
    try:
        if query.inn:
            company = registry.by_inn(query.inn) if registry is not None else None
            if registry is None and lookup is not None:
                name = lookup(query.inn)
                if name and name.strip():
                    company = RegistryCompany(query.inn, name.strip())
            if company is None:
                return None, "ИНН победителя отсутствует в локальном реестре МСП"
            if company.inn != query.inn or not query.matches(company, require_metadata=False):
                return None, "Реквизиты компании противоречат записи реестра по ИНН"
        else:
            candidates = {
                record.inn: record
                for record in registry.by_name(company_name_key(query.name))
                if query.matches(record, require_metadata=True)
            }
            if not candidates:
                return None, "Компания с такими названием, регионом и ОКВЭД отсутствует в реестре МСП"
            if len(candidates) > 1:
                return None, "Записи реестра по названию, региону и ОКВЭД неоднозначны"
            company = next(iter(candidates.values()))
    except OSError:
        if raise_on_dependency_error:
            raise
        return None, "Локальный реестр МСП временно недоступен"

    if not company.is_msp or not is_valid_inn(company.inn):
        return None, "Запись не подтверждает принадлежность к МСП и корректный ИНН"
    return company, ""
