import io
import json
import unittest
from datetime import date
from unittest.mock import Mock, patch

from backend.models.contracts import RawDocument
from ml.classifier import TenderFacts, classify_protocol
from ml.deduplicator import EventIdentity, KnownEvent
from ml.entity_resolver import RegistryCompany, RegistryIndex
from ml.extractor import extract_candidate

PURCHASE = "32400000001"
INN = "7700000009"
COMPANY = "ООО «Тестмонтаж»"
SCOPE = f"Закупка №{PURCHASE}. Лот №4: выполнение строительно-монтажных работ."
WINNER = f"Комиссия решила признать победителем {COMPANY}."
IDENTITY = f'Заявка 42: ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ТЕСТМОНТАЖ", ИНН {INN}.'
OTHER = f"Заявка 43: ООО «Заказчик», ИНН 7800000002."
TEXT = "\n".join((SCOPE, IDENTITY, OTHER, WINNER))


def document(text=TEXT, document_id="protocol-1"):
    return RawDocument.model_validate({
        "document_id": document_id,
        "source": {"name": "Тестовый протокол", "url": "https://example.org/protocol"},
        "text": text,
    })


def facts(**changes):
    fields = {
        "outcome": "won", "purchase_number": PURCHASE, "lot": "4",
        "company_name": COMPANY, "inn": INN, "scope_evidence": SCOPE,
        "evidence": WINNER, "identity_evidence": IDENTITY,
    }
    return TenderFacts.model_validate(fields | changes)


class ExtractorTest(unittest.TestCase):
    def setUp(self):
        self.lookup = Mock(side_effect={INN: COMPANY}.get)

    def test_extracts_verified_candidate_and_reuses_key_for_another_document(self):
        first = extract_candidate(document(), classify=lambda _: facts(), lookup_company=self.lookup)
        second = extract_candidate(document(document_id="mirror"), classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual(first, second)
        self.assertEqual(first.status, "verified")
        self.assertEqual(first.event_type, "construction_tender_won")
        self.assertEqual(first.event_key, f"eis:{PURCHASE}:4")
        self.assertEqual(first.evidence, WINNER)
        self.assertEqual(first.inn, INN)
        self.lookup.assert_called_with(INN)

    def test_rejects_other_participants_inn_even_when_it_is_in_the_document(self):
        candidate = extract_candidate(
            document(),
            classify=lambda _: facts(inn="7800000002", identity_evidence=OTHER),
            lookup_company=self.lookup,
        )
        self.assertEqual(candidate.status, "unverified")
        self.assertIn("другой компании", candidate.reason)
        self.lookup.assert_not_called()

    def test_rejects_inn_with_wrong_checksum_even_when_it_is_in_the_winner_row(self):
        invalid_inn = "7700000000"
        bad_identity = IDENTITY.replace(INN, invalid_inn)
        result = extract_candidate(
            document(TEXT.replace(IDENTITY, bad_identity)),
            classify=lambda _: facts(inn=invalid_inn, identity_evidence=bad_identity),
            lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("контрольных цифр", result.reason)
        self.lookup.assert_not_called()

    def test_can_match_winner_without_inn_by_cited_region_and_okved(self):
        identity = f"{COMPANY}, регион регистрации: Москва, ОКВЭД 41.20."
        doc = document(TEXT.replace(IDENTITY, identity))
        registry = RegistryIndex([
            RegistryCompany(INN, COMPANY, region="г. Москва", okved=("41.20",)),
            RegistryCompany("7800000002", COMPANY, region="Санкт-Петербург", okved=("41.20",)),
            RegistryCompany("5400000004", COMPANY, region="Москва", okved=("43.21",)),
        ])
        confirmed = facts(inn=None, company_region="Москва", company_okved="41.20", identity_evidence=identity)
        result = extract_candidate(doc, classify=lambda _: confirmed, registry=registry)
        self.assertEqual((result.status, result.inn), ("verified", INN))
        ambiguous = confirmed.model_copy(update={"company_okved": None})
        result = extract_candidate(doc, classify=lambda _: ambiguous, registry=registry)
        self.assertEqual(result.status, "unverified")
        self.assertIn("неоднозначны", result.reason)

    def test_region_cannot_be_taken_from_the_project_location(self):
        identity = f"{COMPANY}. Объект строительства: Москва."
        result = extract_candidate(
            document(TEXT.replace(IDENTITY, identity)),
            classify=lambda _: facts(inn=None, company_region="Москва", identity_evidence=identity),
            registry=RegistryIndex([RegistryCompany(INN, COMPANY, region="Москва")]),
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("регион регистрации", result.reason)

    def test_unquoted_company_name_must_not_be_a_prefix_of_the_winner(self):
        winner = "Комиссия решила признать победителем ООО Тестмонтаж Плюс."
        result = extract_candidate(
            document(TEXT.replace(WINNER, winner)), classify=lambda _: facts(evidence=winner),
            lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("название указанного победителя", result.reason)

    def test_registry_entry_must_be_msp(self):
        result = extract_candidate(
            document(), classify=lambda _: facts(),
            registry=RegistryIndex([RegistryCompany(INN, COMPANY, is_msp=False)]),
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("принадлежность к МСП", result.reason)

    def test_rejects_missing_or_non_winning_quote(self):
        for quote in ("Выдуманная цитата", IDENTITY):
            with self.subTest(quote=quote):
                result = extract_candidate(
                    document(), classify=lambda _: facts(evidence=quote), lookup_company=self.lookup,
                )
                self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    def test_rejects_wrong_lot_and_invented_revision(self):
        for parsed in (facts(lot="40"), facts(revision=2)):
            with self.subTest(parsed=parsed):
                result = extract_candidate(document(), classify=lambda _: parsed, lookup_company=self.lookup)
                self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    def test_decision_explicitly_referring_to_another_lot_is_rejected(self):
        evidence = f"По лоту №5 комиссия решила признать победителем {COMPANY}."
        result = extract_candidate(
            document(TEXT.replace(WINNER, evidence)), classify=lambda _: facts(evidence=evidence),
            lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("другой лот", result.reason)

    def test_semantic_duplicate_does_not_become_another_publication(self):
        day = date(2026, 12, 4)
        date_quote = "Дата подведения итогов: 04.12.2026."
        doc = document(f"{TEXT}\n{date_quote}")
        parsed = facts(event_date=day, date_evidence=date_quote)
        identity = EventIdentity(INN, "construction_tender_won", day, {"lot": "4", "purchase_number": PURCHASE})
        duplicate = extract_candidate(
            doc, classify=lambda _: parsed, lookup_company=self.lookup,
            known_events=[KnownEvent("another:source", identity)],
        )
        original = extract_candidate(
            doc, classify=lambda _: parsed, lookup_company=self.lookup,
            known_events=[KnownEvent(f"eis:{PURCHASE}:4", identity)],
        )
        self.assertEqual(duplicate.status, "unverified")
        self.assertIn("совпадает", duplicate.reason)
        self.assertEqual(original.status, "verified")

    def test_unproven_date_cannot_be_used_for_matching_or_publication(self):
        date_quote = "Дата подведения итогов: 04.12.2026."
        result = extract_candidate(
            document(f"{TEXT}\n{date_quote}"),
            classify=lambda _: facts(event_date=date(2026, 12, 5), date_evidence=date_quote),
            lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("дату", result.reason)

    def test_unknown_inn_and_unplugged_registry_are_unverified(self):
        unknown = extract_candidate(document(), classify=lambda _: facts(), lookup_company=lambda _: None)
        disconnected = extract_candidate(document(), classify=lambda _: facts())
        self.assertEqual(unknown.status, "unverified")
        self.assertIn("отсутствует", unknown.reason)
        self.assertIn("не подключён", disconnected.reason)

    def test_cancellation_requires_evidence_and_a_higher_revision(self):
        quote = "Решение о победителе закупки по лоту №4 отменено."
        parsed = facts(outcome="cancelled", evidence=quote, revision=2)
        confirmed = extract_candidate(document(f"{TEXT}\nРедакция №2\n{quote}"), classify=lambda _: parsed)
        invented = extract_candidate(document(f"{TEXT}\n{quote}"), classify=lambda _: parsed)
        self.assertEqual(confirmed.status, "cancelled")
        self.assertEqual(confirmed.event_key, f"eis:{PURCHASE}:4")
        self.assertEqual(confirmed.revision, 2)
        self.assertEqual(invented.status, "unverified")

    @patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=True)
    def test_missing_api_key_produces_diagnostic(self):
        result = extract_candidate(document())
        self.assertEqual(result.status, "unverified")
        self.assertIn("DEEPSEEK_API_KEY", result.reason)

    @patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
    @patch("ml.llm_adapter.urlopen")
    def test_model_response_is_validated(self, urlopen):
        body = {"choices": [{"message": {"content": facts().model_dump_json()}}]}
        urlopen.return_value = io.BytesIO(json.dumps(body).encode())
        result = classify_protocol(TEXT)
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["messages"][-1]["content"], TEXT)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(result.inn, INN)


if __name__ == "__main__":
    unittest.main()
