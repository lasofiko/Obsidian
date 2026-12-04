"""Идентификатор закупки и поиск дублей по подтверждённым фактам."""

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from ml.entity_resolver import is_valid_inn, normalize_text


def normalize_lot(lot: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", lot).casefold().split())


def tender_event_key(purchase_number: str, lot: str) -> str:
    return f"eis:{purchase_number}:{normalize_lot(lot)}"


Fingerprint = tuple[str, str, date, tuple[tuple[str, str], ...]]


@dataclass(frozen=True)
class EventIdentity:
    inn: str
    event_type: str
    event_date: date | None
    attributes: Mapping[str, str]

    def fingerprint(self) -> Fingerprint | None:
        attributes = tuple(sorted(
            (normalize_text(name), normalize_text(value))
            for name, value in self.attributes.items()
            if name.strip() and value.strip()
        ))
        if self.event_date is None or not self.event_type.strip() or not attributes or not is_valid_inn(self.inn):
            return None
        return self.inn, normalize_text(self.event_type), self.event_date, attributes


@dataclass(frozen=True)
class KnownEvent:
    key: str
    identity: EventIdentity


def find_duplicate_keys(identity: EventIdentity, events: Iterable[KnownEvent]) -> set[str]:
    fingerprint = identity.fingerprint()
    if fingerprint is None:
        return set()
    return {event.key for event in events if event.identity.fingerprint() == fingerprint}
