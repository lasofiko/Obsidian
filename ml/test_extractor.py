import io
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

from backend.models.contracts import RawDocument
from collectors.fns import import_snapshot
from ml.classifier import TenderFacts, classify_protocol
from ml.deduplicator import EventIdentity, KnownEvent
from ml.entity_resolver import RegistryCompany, RegistryIndex
from ml.extractor import extract_candidate
from ml.validator import CancellationTarget

PURCHASE = "32400000001"
INN = "7700000009"
COMPANY = "ООО «Тестмонтаж»"
SCOPE = f"Закупка №{PURCHASE}. Лот №4: выполнение строительно-монтажных работ."
WINNER = f"Комиссия решила признать победителем {COMPANY}."
IDENTITY = f'Заявка 42: ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ТЕСТМОНТАЖ", ИНН {INN}.'
OTHER = f"Заявка 43: ООО «Заказчик», ИНН 7800000002."
TEXT = "\n".join((SCOPE, IDENTITY, OTHER, WINNER))
RAD_TEXT = """Протокол заседания по подведению итогов закупочной процедуры
Дата подписания протокола: 04.12.2026
Способ и предмет закупки: запрос цен по лоту: «строительство ВЛ».
Опубликовано на официальной площадке (далее ЭТП): № 32400000001.
ООО «Другая компания», ИНН 7800000002, место 2.
Решение закупочной комиссии:
3. По результатам ранжировки заявок признать Победителем запроса цен:
ООО «ТМ» (Общество с ограниченной ответственностью «Тестмонтаж», ИНН 7700000009, КПП 770001001).
4. Поручить уведомить участников."""


class DocumentWithMetadata(RawDocument):
    metadata: dict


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

    def test_rejects_winner_identity_cited_only_in_another_lot(self):
        text = "\n".join((SCOPE, WINNER, "Лот №5.", IDENTITY))
        result = extract_candidate(document(text), classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    def test_uses_identity_offset_in_the_winning_lot_if_the_quote_is_repeated(self):
        text = "\n".join(("Лот №5.", IDENTITY, SCOPE, IDENTITY, WINNER))
        result = extract_candidate(document(text), classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual(result.status, "verified")
        identity = next(item for item in result.evidence_items if item.kind == "identity")
        self.assertEqual(identity.start, text.rindex(IDENTITY))

    def test_rejects_identity_from_another_procurement_with_the_same_lot_number(self):
        text = "\n".join((SCOPE, WINNER, SCOPE.replace(PURCHASE, "32400000002"), IDENTITY))
        result = extract_candidate(document(text), classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    def test_rejects_identity_from_customer_row_with_the_winners_name(self):
        company = f"{COMPANY}, ИНН {INN}."
        for heading in ("Заказчик: ", "Наименование заказчика: ", "Организатор закупки:\n"):
            customer = heading + company
            text = "\n".join((SCOPE, customer, WINNER))
            for identity in (customer, company):
                with self.subTest(identity=identity, heading=heading):
                    result = extract_candidate(document(text), classify=lambda _: facts(identity_evidence=identity),
                                               lookup_company=self.lookup)
                    self.assertEqual(result.status, "unverified")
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

    @patch("collectors.fns.lookup_company", side_effect=FileNotFoundError)
    def test_unknown_inn_and_unavailable_registry_are_unverified(self, _lookup):
        unknown = extract_candidate(document(), classify=lambda _: facts(), lookup_company=lambda _: None)
        disconnected = extract_candidate(document(), classify=lambda _: facts())
        self.assertEqual(unknown.status, "unverified")
        self.assertIn("отсутствует", unknown.reason)
        self.assertIn("недоступен", disconnected.reason)

    def test_unrelated_version_after_cancellation_does_not_upgrade_it(self):
        ending = "\nИтоги закупки отменены.\nРедакция №3\nСправочная информация."
        result = extract_candidate(document(TEXT + ending), classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    def test_cancelled_quote_in_different_lot_does_not_retract_winner(self):
        for section, quote in (
            ("В лоте №5 итоги закупки отменены.", "В лоте №5 итоги закупки отменены."),
            ("Лот №5. Итоги закупки отменены.", "Итоги закупки отменены."),
        ):
            with self.subTest(quote=quote):
                result = extract_candidate(document(f"{TEXT}\nРедакция №2\n{section}"),
                                           classify=lambda _: facts(outcome="cancelled", evidence=quote, revision=2))
                self.assertEqual(result.status, "unverified")

    def test_cancellation_requires_evidence_and_a_higher_revision(self):
        quote = "Решение о победителе закупки по лоту №4 отменено."
        parsed = facts(outcome="cancelled", evidence=quote, revision=2)
        confirmed = extract_candidate(document(f"{TEXT}\nРедакция №2\n{quote}"), classify=lambda _: parsed)
        invented = extract_candidate(document(f"{TEXT}\n{quote}"), classify=lambda _: parsed)
        self.assertEqual(confirmed.status, "cancelled")
        self.assertEqual(confirmed.event_key, f"eis:{PURCHASE}:4")
        self.assertEqual(confirmed.revision, 2)
        self.assertEqual(invented.status, "unverified")

    def test_applicant_request_cannot_retract_a_winner(self):
        request = "Заявитель просит отменить итоги закупки по лоту №4."
        doc = document(f"{TEXT}\nРедакция №2\n{request}")
        for quote in (request, "отменить итоги закупки по лоту №4."):
            with self.subTest(quote=quote):
                candidate = extract_candidate(
                    doc, classify=lambda _: facts(outcome="cancelled", revision=2, evidence=quote),
                    lookup_company=self.lookup,
                )
                self.assertEqual(candidate.status, "unverified")
        self.lookup.assert_not_called()
        self.assertEqual(
            extract_candidate(doc, classify=lambda _: facts(), lookup_company=self.lookup).status,
            "verified",
        )

    def test_commission_decision_with_infinitive_is_a_cancellation(self):
        decision = "Комиссия решила отменить итоги закупки по лоту №4."
        doc = document(f"{TEXT}\nРедакция №2\n{decision}")
        self.assertEqual(extract_candidate(doc, classify=lambda _: facts()).status, "cancelled")

    def test_cancellation_remains_valid_with_request_to_notify_participants(self):
        decision = "Комиссия решила отменить итоги закупки по лоту №4 и просит уведомить участников."
        doc = document(f"{TEXT}\nРедакция №2\n{decision}")
        for parsed in (facts(), facts(outcome="cancelled", revision=2, evidence=decision)):
            with self.subTest(outcome=parsed.outcome):
                result = extract_candidate(doc, classify=lambda _: parsed, lookup_company=self.lookup)
                self.assertEqual((result.status, result.revision, result.evidence), ("cancelled", 2, decision))
        self.lookup.assert_not_called()

    def test_cancellation_of_a_commission_meeting_does_not_cancel_results(self):
        decision = "Заседание комиссии по подведению итогов закупки по лоту №4 отменено."
        doc = document(f"{TEXT}\nРедакция №2\n{decision}")
        result = extract_candidate(doc, classify=lambda _: facts(), lookup_company=self.lookup)
        self.assertEqual((result.status, result.revision), ("verified", 1))

        for text in (doc.text, doc.text[:-1] + ", итоги закупки отменены."):
            with self.subTest(text=text):
                parsed = facts(outcome="cancelled", revision=2, evidence=decision[:-1])
                result = extract_candidate(document(text), classify=lambda _: parsed)
                self.assertEqual(result.status, "unverified")

    def test_conflicting_winner_in_purchase_winner_heading(self):
        decision = "Победитель закупки: ООО «Другая компания»."
        result = extract_candidate(
            document(f"{TEXT}\n{decision}"), classify=lambda _: facts(), lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("разные победители", result.reason)
        self.lookup.assert_not_called()

    def test_conflicting_winner_in_auction_award_decision(self):
        decision = "Победителем аукциона признано ООО «Другая компания»."
        result = extract_candidate(
            document(f"{TEXT}\n{decision}"), classify=lambda _: facts(), lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("разные победители", result.reason)
        self.lookup.assert_not_called()

    def test_different_final_winners_in_one_protocol_are_unverified(self):
        other_company = "ООО «Другая компания»"
        statements = (
            f"Комиссия решила признать победителем {other_company}.",
            f"Комиссия решила признать победителем {other_company} и просит уведомить участников.",
            f"Победителем по лоту №4 признано {other_company}.",
            "Комиссия решила признать победителем ООО Другая компания.",
            f"Комиссия признала победителем {COMPANY}, ИНН 7800000002.",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                result = extract_candidate(
                    document(f"{TEXT}\n{statement}"), classify=lambda _: facts(), lookup_company=self.lookup,
                )
                self.assertEqual(result.status, "unverified")
                self.assertIn("разные победители", result.reason)

        second = statements[0]
        result = extract_candidate(
            document(f"{TEXT}\n{second}"),
            classify=lambda _: facts(company_name=other_company, evidence=second),
            lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("разные победители", result.reason)
        self.lookup.assert_not_called()

    def test_different_winners_in_consecutive_lines_without_punctuation(self):
        first = f"Признать победителем {COMPANY}"
        second = "Признать победителем ООО «Другая компания»"
        result = extract_candidate(
            document(f"{SCOPE}\n{IDENTITY}\n{first}\n{second}"),
            classify=lambda _: facts(evidence=first), lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("разные победители", result.reason)
        self.lookup.assert_not_called()

    def test_repeated_winner_or_decision_for_another_lot_is_not_a_conflict(self):
        for statement in (
            f"Победитель: {COMPANY}.",
            "Лот №5. Комиссия решила признать победителем ООО «Другая компания».",
            "Заявитель просит признать победителем ООО «Другая компания».",
        ):
            with self.subTest(statement=statement):
                result = extract_candidate(
                    document(f"{TEXT}\n{statement}"), classify=lambda _: facts(), lookup_company=self.lookup,
                )
                self.assertEqual(result.status, "verified")

    def test_winner_is_not_verified_when_the_model_misses_later_unversioned_cancellation(self):
        quote = "Позднейшим решением комиссии итоги закупки отменены."
        result = extract_candidate(
            document(f"{TEXT}\n{quote}"), classify=lambda _: facts(), lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.assertIn("позднейшей отмене", result.reason)
        self.lookup.assert_not_called()

    def test_later_cancellation_with_a_higher_revision_replaces_the_model_winner(self):
        quote = f"Позднейшим решением комиссии итоги закупки №{PURCHASE} по лоту №4 отменены."
        examples = ((f"Редакция №2\n{quote}", 1), (f"{quote}\nРедакция №2", 2))
        for later_section, model_revision in examples:
            with self.subTest(later_section=later_section, model_revision=model_revision):
                result = extract_candidate(
                    document(f"Редакция №1\n{TEXT}\n{later_section}"),
                    classify=lambda _: facts(revision=model_revision), lookup_company=self.lookup,
                )
                self.assertEqual((result.status, result.event_key, result.revision, result.evidence),
                                 ("cancelled", f"eis:{PURCHASE}:4", 2, quote))
        self.lookup.assert_not_called()

    def test_other_lot_other_purchase_and_negated_cancellation_preserve_winner(self):
        alternatives = (
            "Позднейшим решением комиссии итоги закупки по лоту №5 отменены.",
            "Лот №5.\nПозднейшим решением комиссии итоги закупки отменены.",
            "Позднейшим решением комиссии итоги закупки №32400000002 по лоту №4 отменены.",
            "Позднейшим решением комиссии итоги закупки по лоту №4 не отменены.",
        )
        for quote in alternatives:
            with self.subTest(quote=quote):
                result = extract_candidate(
                    document(f"Редакция №1\n{TEXT}\nРедакция №2\n{quote}"),
                    classify=lambda _: facts(revision=1), lookup_company=self.lookup,
                )
                self.assertEqual((result.status, result.revision, result.evidence), ("verified", 1, WINNER))

    def test_later_cancellation_requires_an_unambiguous_increase_in_revision(self):
        quote = "Позднейшим решением комиссии итоги закупки по лоту №4 отменены."
        for revisions in ("Редакция №2", "Редакция №3\nРедакция №4"):
            with self.subTest(revisions=revisions):
                result = extract_candidate(
                    document(f"Редакция №2\n{TEXT}\n{revisions}\n{quote}"),
                    classify=lambda _: facts(revision=2), lookup_company=self.lookup,
                )
                self.assertEqual(result.status, "unverified")
                self.assertIn("ревизия не подтверждена", result.reason)
        self.lookup.assert_not_called()

    def test_implicit_cancellation_with_multiple_lots_cannot_revoke_a_specific_result(self):
        quote = "Позднейшим решением комиссии итоги закупки отменены."
        result = extract_candidate(
            document(f"Лот №5: поставка материалов.\n{TEXT}\nРедакция №2\n{quote}"),
            classify=lambda _: facts(), lookup_company=self.lookup,
        )
        self.assertEqual(result.status, "unverified")
        self.lookup.assert_not_called()

    @patch("ml.llm_adapter._read_gateway_file", return_value={})
    @patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=True)
    def test_missing_api_key_produces_diagnostic(self, _read_gateway):
        result = extract_candidate(document())
        self.assertEqual(result.status, "unverified")
        self.assertIn("DEEPSEEK_API_KEY", result.reason)

    @patch("ml.llm_adapter._read_gateway_file", return_value={})
    @patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
    @patch("ml.llm_adapter.urlopen")
    def test_model_response_is_validated(self, urlopen, _read_gateway):
        body = {"choices": [{"message": {"content": facts().model_dump_json()}}]}
        urlopen.return_value = io.BytesIO(json.dumps(body).encode())
        result = classify_protocol(TEXT)
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["messages"][-1]["content"], TEXT)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(result.inn, INN)


class RadProtocolTest(unittest.TestCase):
    def test_worker_local_only_defers_model_dependent_documents(self):
        from backend.ml_integration import ModelUnavailable, extract_registered

        with patch.dict("os.environ", {"TENDER_LOCAL_ONLY": "1"}), patch(
            "backend.ml_integration.classify_protocol", side_effect=AssertionError("Unexpected LLM call"),
        ) as classify:
            with self.assertRaises(ModelUnavailable):
                extract_registered(document())
        classify.assert_not_called()

    def test_rad_docx_requires_source_lot_and_agreement_with_quoted_winner(self):
        from backend.processing import QueuedDocument

        text = RAD_TEXT.replace('по лоту: «строительство ВЛ»', '«строительство ВЛ»').replace(
            'ООО «ТМ» (Общество с ограниченной ответственностью «Тестмонтаж», ИНН 7700000009, КПП 770001001)',
            'ООО «Тестмонтаж» ИНН/КПП 7700000009/770001001',
        )
        protocol = {"kind": "final", "representation": "docx", "purchase_number": PURCHASE}
        winner = {"role": "winner", "inn": INN, "lot_number": "1"}
        cases = (
            ([winner], "verified"),
            ([{**winner, "inn": "7800000002"}], "unverified"),
            ([winner, {"role": "participant", "lot_number": "2"}], "unverified"),
            ([], "unverified"),
        )
        for participants, status in cases:
            with self.subTest(participants=participants):
                document = QueuedDocument(**self.rad_document(text).model_dump(),
                                          metadata={"protocol": {**protocol, "participants": participants}})
                no_model = Mock(side_effect=AssertionError("Unexpected LLM call"))
                candidate = extract_candidate(document, classify=no_model, lookup_company=lambda _: COMPANY)
                self.assertEqual(candidate.status, status)
                no_model.assert_not_called()
                if status == "verified":
                    self.assertEqual(candidate.event_key, f"eis:{PURCHASE}:1")
                    self.assertIn(candidate.evidence, text)

    @patch("backend.ml_integration.classify_protocol", side_effect=AssertionError("Unexpected LLM call"))
    def test_worker_recognizes_rad_with_short_or_full_postgres_name(self, classify):
        from backend.ml_integration import extract_registered
        from backend.repositories.ml_registry import PostgresRegistry

        for name in ('ООО «ТМ»', COMPANY):
            with self.subTest(name=name), patch.object(
                PostgresRegistry, "by_inn", return_value=RegistryCompany(INN, name)
            ) as by_inn:
                candidate = extract_registered(self.rad_document())
                self.assertEqual((candidate.status, candidate.inn, candidate.company_name), ("verified", INN, name))
                by_inn.assert_called_once_with(INN)
        classify.assert_not_called()

    def rad_document(self, text=RAD_TEXT):
        return RawDocument(
            document_id="rad-protocol",
            source={"name": "РАД", "url": "https://tender.lot-online.ru/example"},
            text=text,
        )

    @patch("ml.extractor.classify_protocol")
    def test_default_entry_point_reads_imported_registry_and_returns_winner(self, classify):
        root = Path(self.enterContext(TemporaryDirectory()))
        snapshot = root / "data-10112026-structure-12052026.zip"
        database = root / "msp.sqlite3"
        with ZipFile(snapshot, "w") as archive:
            archive.writestr(
                "part.xml",
                f'<Файл КолДок="1"><Документ ДатаСост="10.11.2026" КатСубМСП="2">'
                f'<ОргВклМСП ИННЮЛ="{INN}" НаимОрг="Общество с ограниченной ответственностью «Тестмонтаж»"'
                f' НаимОргСокр="{COMPANY}"/></Документ></Файл>',
            )
        import_snapshot(snapshot, database=database)
        doc = self.rad_document()
        with patch.dict("os.environ", {"MSP_DB_PATH": str(database)}):
            candidate = extract_candidate(doc)
            replay = extract_candidate(self.rad_document())
        self.assertEqual(candidate, replay)
        self.assertEqual((candidate.status, candidate.event_type, candidate.inn),
                         ("verified", "construction_tender_won", INN))
        self.assertEqual(candidate.event_key, f"eis:{PURCHASE}:1")
        self.assertIn(candidate.evidence, doc.text)
        self.assertIn(f"ИНН {INN}", candidate.evidence)
        self.assertIn("найден в локальном реестре МСП", candidate.reason)
        classify.assert_not_called()

    @patch("ml.extractor.classify_protocol")
    def test_contradictory_rad_decisions_do_not_reach_the_registry(self, classify):
        lookup = Mock()
        extra_decisions = (
            "\n5. Признать победителем ООО «Другая компания».",
            "\n5. Итоги закупки отменены.",
            "\n5. Победитель не определён.",
        )
        for extra in extra_decisions:
            with self.subTest(extra=extra):
                result = extract_candidate(self.rad_document(RAD_TEXT + extra), lookup_company=lookup)
                self.assertEqual(result.status, "unverified")
        lookup.assert_not_called()
        classify.assert_not_called()

    def test_rad_refusal_to_proceed_is_handled_without_the_model(self):
        heading, _, _ = RAD_TEXT.partition("Решение закупочной комиссии:")
        text = (
            f"{heading}Решение закупочной комиссии:\nРанжировать заявки.\n"
            "Принято решение об отказе от дальнейшего проведения закупочной процедуры."
        )
        classify = Mock()
        lookup = Mock()
        candidate = extract_candidate(self.rad_document(text), classify=classify, lookup_company=lookup)
        self.assertEqual(candidate.status, "unverified")
        classify.assert_not_called()
        lookup.assert_not_called()

    def test_second_company_in_winning_clause_is_ambiguous(self):
        text = RAD_TEXT.replace("КПП 770001001).", "КПП 770001001) и ООО «Другая», ИНН 7800000002.")
        lookup = Mock()
        result = extract_candidate(self.rad_document(text), lookup_company=lookup)
        self.assertEqual(result.status, "unverified")
        lookup.assert_not_called()

    @patch("ml.extractor.classify_protocol")
    def test_rad_uses_the_same_cancellation_check(self, classify):
        lookup = Mock(return_value=COMPANY)
        cases = (
            ("Позднейшим решением комиссии итоги закупки отменены.", "cancelled"),
            ("Позднейшим решением комиссии итоги закупки не отменены.", "verified"),
            ("Позднейшим решением комиссии итоги закупки по лоту №2 отменены.", "verified"),
        )
        for quote, expected in cases:
            with self.subTest(quote=quote):
                doc = self.rad_document(f"{RAD_TEXT}\nРедакция №2\n{quote}")
                result = extract_candidate(doc, lookup_company=lookup)
                self.assertEqual((result.status, result.event_key), (expected, f"eis:{PURCHASE}:1"))
                if expected == "cancelled":
                    self.assertEqual((result.revision, result.evidence), (2, quote))
        classify.assert_not_called()


class DecisionContextTest(unittest.TestCase):
    def test_request_negation_and_another_lot_cannot_confirm_a_win(self):
        quote = f"признать победителем {COMPANY}."
        for prefix in ("Заявитель просит ", "Заявитель предлагает ", "Комиссия решила не ",
                       "Лот №5. Комиссия решила "):
            with self.subTest(prefix=prefix):
                candidate = extract_candidate(document(TEXT.replace(WINNER, prefix + quote)),
                                              classify=lambda _: facts(evidence=quote),
                                              lookup_company=lambda _: COMPANY)
                self.assertEqual(candidate.status, "unverified")

    def test_refusal_proposal_and_draft_cannot_confirm_a_win(self):
        decision = f"признать победителем {COMPANY}."
        for prefix in (
            "Комиссия отказалась ",
            "Проект решения комиссии: ",
            "Председатель предложил ",
            "Решение: отклонить предложение ",
            "Проект решения комиссии.\n\n1. ",
            "Председатель считает, что нужно ",
            "Заявитель решил ",
        ):
            for quote in (decision, prefix + decision):
                with self.subTest(prefix=prefix, quote=quote):
                    lookup = Mock(return_value=COMPANY)
                    candidate = extract_candidate(document(TEXT.replace(WINNER, prefix + decision)),
                                                  classify=lambda _: facts(evidence=quote), lookup_company=lookup)
                    self.assertEqual(candidate.status, "unverified")
                    lookup.assert_not_called()

    def test_authoritative_heading_can_precede_the_cited_operative_clause(self):
        quote = f"Признать победителем {COMPANY}."
        result = extract_candidate(document(TEXT.replace(WINNER, f"Решение закупочной комиссии:\n\n1. {quote}")),
                                   classify=lambda _: facts(evidence=quote), lookup_company=lambda _: COMPANY)
        self.assertEqual((result.status, result.evidence), ("verified", quote))

    def test_proposed_different_winner_is_not_a_final_conflict(self):
        proposal = "Председатель предложил признать победителем ООО «Другая компания»."
        result = extract_candidate(document(f"{TEXT}\n{proposal}"), classify=lambda _: facts(),
                                   lookup_company=lambda _: COMPANY)
        self.assertEqual(result.status, "verified")

    def test_subject_distinguishes_works_from_supplies_and_services_on_both_paths(self):
        for subject, expected in (
            ("поставка бетона для строительства школы", "unverified"),
            ("разработка проектной документации для реконструкции школы", "unverified"),
            ("строительный контроль при выполнении строительно-монтажных работ", "unverified"),
            ("поставка материалов и выполнение строительных работ", "unverified"),
            ("выполнение строительных работ по проектной документации", "verified"),
            ("капитальный ремонт школы", "verified"),
        ):
            with self.subTest(subject=subject):
                scope = SCOPE.replace("выполнение строительно-монтажных работ", subject)
                parsed = extract_candidate(document(TEXT.replace(SCOPE, scope)),
                                           classify=lambda _: facts(scope_evidence=scope),
                                           lookup_company=lambda _: COMPANY)
                rad = RawDocument(document_id="rad", source={"name": "РАД", "url": "https://tender.lot-online.ru/example"},
                                  text=RAD_TEXT.replace("строительство ВЛ", subject))
                local = extract_candidate(rad, classify=Mock(side_effect=AssertionError("Unexpected LLM call")),
                                          lookup_company=lambda _: COMPANY)
                self.assertEqual((parsed.status, local.status), (expected, expected))


class StructuredProtocolTest(unittest.TestCase):
    def test_rad_uses_the_matching_lot_and_verbatim_inn_kpp(self):
        text = RAD_TEXT.replace("по лоту: ", "").replace(
            f"ООО «ТМ» (Общество с ограниченной ответственностью «Тестмонтаж», ИНН {INN}, КПП 770001001)",
            f"{COMPANY} ИНН/КПП {INN}/770001001",
        )
        raw = DocumentWithMetadata(
            document_id="rad-final", source={"name": "РАД", "url": "https://tender.lot-online.ru/example"}, text=text,
            metadata={"protocol": {"kind": "final", "representation": "docx", "purchase_number": PURCHASE,
                                   "participants": [{"role": "winner", "lot_number": "4", "inn": INN, "name": COMPANY}]}},
        )
        classify = Mock(side_effect=AssertionError("Unexpected LLM call"))
        candidate = extract_candidate(raw, classify=classify, lookup_company=lambda _: COMPANY)
        self.assertEqual((candidate.status, candidate.event_key, candidate.inn), ("verified", f"eis:{PURCHASE}:4", INN))
        self.assertIn(candidate.evidence, text)
        self.assertIn(f"ИНН/КПП {INN}/770001001", candidate.evidence)
        self.assertEqual(extract_candidate(raw.model_copy(update={"metadata": {}}), classify=classify).status, "unverified")
        classify.assert_not_called()

    def test_only_final_originals_with_consistent_metadata_are_verified(self):
        raw = document()
        protocol = {"kind": "final", "purchase_number": PURCHASE,
                    "participants": [{"role": "winner", "lot_number": "4", "inn": INN, "name": COMPANY}]}
        for changes in (
            {"kind": "protocol"},
            {"representation": "structured"},
            {"purchase_number": "32616569648"},
            {"participants": [{"role": "participant", "lot_number": "5"}]},
            {"participants": [{"role": "winner", "inn": "7800000002"}]},
        ):
            with self.subTest(changes=changes):
                supplied = DocumentWithMetadata(**raw.model_dump(), metadata={"protocol": protocol | changes})
                lookup = Mock(return_value=COMPANY)
                result = extract_candidate(supplied, classify=lambda _: facts(), lookup_company=lookup)
                self.assertEqual(result.status, "unverified")
                lookup.assert_not_called()

    def test_separate_cancellation_is_bound_to_original_decision(self):
        quote = f"Комиссия решила отменить итоговый протокол № TEST-01 закупки № {PURCHASE} по лоту №4."
        raw = DocumentWithMetadata(
            **document(f"Версия №1\n\n{quote}").model_dump(),
            metadata={"protocol": {"kind": "cancellation", "purchase_number": PURCHASE, "revision": "1"}},
        )
        target = CancellationTarget(PURCHASE, "4", "TEST-01", 1, 2)
        classify = Mock(side_effect=AssertionError("Unexpected LLM call"))
        result = extract_candidate(raw, classify=classify, cancellation_target=target)
        self.assertEqual((result.status, result.event_key, result.revision, result.evidence),
                         ("cancelled", f"eis:{PURCHASE}:4", 2, quote))
        self.assertEqual(extract_candidate(raw, classify=classify).status, "unverified")
        for text in (
            raw.text.replace("TEST-01", "OTHER"),
            raw.text.replace("№4.", "№5."),
            raw.text.replace("Комиссия решила", "Участники просят"),
            raw.text.replace(quote, f"Проект решения комиссии.\n\n{quote}"),
        ):
            with self.subTest(text=text):
                rejected = extract_candidate(raw.model_copy(update={"text": text}), classify=classify,
                                             cancellation_target=target)
                self.assertEqual(rejected.status, "unverified")
        classify.assert_not_called()


class WinnerBindingTest(unittest.TestCase):
    def test_company_mentioned_in_notification_is_not_the_winner(self):
        for evidence in (
            f"Комиссия решила признать победителем участника №43, уведомить {COMPANY}.",
            f"Комиссия решила признать победителем ГК Строй, уведомить {COMPANY}.",
            f"Комиссия решила признать победителем по лоту №4. {COMPANY} уведомили о решении.",
        ):
            with self.subTest(evidence=evidence):
                lookup = Mock(return_value=COMPANY)
                result = extract_candidate(document(TEXT.replace(WINNER, evidence)),
                                           classify=lambda _: facts(evidence=evidence), lookup_company=lookup)
                self.assertEqual(result.status, "unverified")
                lookup.assert_not_called()

    def test_company_can_be_resolved_through_its_winning_bid(self):
        evidence = "Комиссия решила признать победителем участника №42."
        lookup = Mock(return_value=COMPANY)
        result = extract_candidate(document(TEXT.replace(WINNER, evidence)),
                                   classify=lambda _: facts(evidence=evidence), lookup_company=lookup)
        self.assertEqual((result.status, result.inn, result.evidence), ("verified", INN, evidence))
        lookup.assert_called_once_with(INN)

    def test_duplicate_bid_number_or_other_lot_cannot_establish_the_winner(self):
        evidence = "Комиссия решила признать победителем участника №42."
        duplicate = OTHER.replace("Заявка 43", "Заявка 42")
        for text in (
            TEXT.replace(OTHER, duplicate),
            f"{SCOPE}\nЛот №5.\n{IDENTITY}\nЛот №4.\n{WINNER}",
        ):
            with self.subTest(text=text):
                lookup = Mock(return_value=COMPANY)
                result = extract_candidate(document(text.replace(WINNER, evidence)),
                                           classify=lambda _: facts(evidence=evidence), lookup_company=lookup)
                self.assertEqual(result.status, "unverified")
                lookup.assert_not_called()

    def test_customer_inn_next_to_winner_name_is_not_winner_inn(self):
        for separator in (". ", "\n", ", "):
            identity = f"Участник {COMPANY}{separator}Заказчик: ИНН {INN}."
            with self.subTest(separator=separator):
                lookup = Mock(return_value=COMPANY)
                result = extract_candidate(document(TEXT.replace(IDENTITY, identity)),
                                           classify=lambda _: facts(identity_evidence=identity),
                                           lookup_company=lookup)
                self.assertEqual(result.status, "unverified")
                lookup.assert_not_called()

    def test_inn_cannot_be_quoted_without_its_final_digits(self):
        identity = f"{COMPANY}, ИНН {INN}"
        lookup = Mock(return_value=COMPANY)
        result = extract_candidate(document(TEXT.replace(IDENTITY, f"{identity}12.")),
                                   classify=lambda _: facts(identity_evidence=identity), lookup_company=lookup)
        self.assertEqual(result.status, "unverified")
        lookup.assert_not_called()

    def test_registry_attributes_belong_to_same_company_record(self):
        registry = RegistryIndex([RegistryCompany(INN, COMPANY, region="г. Москва", okved=("41.20",))])
        for separator, status in ((" | ", "verified"), (". Заказчик: ", "unverified")):
            identity = f"{COMPANY}{separator}регион регистрации: г. Москва, ОКВЭД 41.20."
            with self.subTest(separator=separator):
                result = extract_candidate(
                    document(TEXT.replace(IDENTITY, identity)),
                    classify=lambda _: facts(inn=None, company_region="г. Москва", company_okved="41.20",
                                             identity_evidence=identity),
                    registry=registry,
                )
                self.assertEqual(result.status, status)


if __name__ == "__main__":
    unittest.main()
