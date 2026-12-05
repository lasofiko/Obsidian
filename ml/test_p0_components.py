import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from ml.classifier import classify_protocol
from ml.deduplicator import EventIdentity, KnownEvent, find_duplicate_keys
from ml.entity_resolver import CompanyQuery, RegistryCompany, RegistryIndex, is_valid_inn, resolve_company
from ml.llm_adapter import MAX_INPUT_CHARS, ChatCompletionsAdapter, ClassificationError, DocumentTooLong, model_from_environment


class MatcherTest(unittest.TestCase):
    def setUp(self):
        self.company = RegistryCompany(
            "7700000009", "ООО «Аврора»", region="г. Москва", region_code="77",
            okved=("41.20",), aliases=("Аврора Строй",),
        )
        self.registry = RegistryIndex([self.company])

    def test_checks_both_formats_of_inn(self):
        for inn in ("3663125835", "500100732259"):
            with self.subTest(inn=inn):
                self.assertTrue(is_valid_inn(inn))
        for inn in ("3663125836", "500100732258", "0000000000", "１２３４５６７８９０"):
            with self.subTest(inn=inn):
                self.assertFalse(is_valid_inn(inn))

    def test_matches_lookup_by_name_inn_and_region_code(self):
        for query in (
            CompanyQuery("Аврора Строй"),
            CompanyQuery("общество с ограниченной ответственностью «АВРОРА»"),
            CompanyQuery("ООО Аврора", "7700000009", "77", "41.20"),
        ):
            with self.subTest(query=query):
                self.assertEqual(resolve_company(query, registry=self.registry), (self.company, ""))

    def test_does_not_fall_back_to_name_when_an_explicit_inn_conflicts(self):
        company, reason = resolve_company(CompanyQuery("ООО Аврора", "7800000002"), registry=self.registry)
        self.assertIsNone(company)
        self.assertIn("ИНН победителя отсутствует", reason)

    def test_reports_contradiction_in_registry_record(self):
        for query in (
            CompanyQuery("ООО Другая", "7700000009"),
            CompanyQuery("ООО Аврора", "7700000009", "78"),
            CompanyQuery("ООО Аврора", "7700000009", okved="99.00"),
        ):
            with self.subTest(query=query):
                company, reason = resolve_company(query, registry=self.registry)
                self.assertIsNone(company)
                self.assertIn("противоречат", reason)


class DuplicateTest(unittest.TestCase):
    def test_requires_company_type_date_and_attributes(self):
        day = date(2026, 12, 4)
        identity = EventIdentity("3663125835", "construction_tender_won", day, {"lot": "4", "purchase": "123"})
        cases = {
            "same": EventIdentity("3663125835", "CONSTRUCTION_TENDER_WON", day, {"purchase": "123", "lot": " 4 "}),
            "other-company": EventIdentity("7700000009", "construction_tender_won", day, identity.attributes),
            "other-type": EventIdentity(identity.inn, "contract_signed", day, identity.attributes),
            "other-date": EventIdentity(identity.inn, identity.event_type, date(2026, 12, 3), identity.attributes),
            "other-lot": EventIdentity(identity.inn, identity.event_type, day, {"purchase": "123", "lot": "5"}),
            "other-purchase": EventIdentity(identity.inn, identity.event_type, day, {"purchase": "321", "lot": "4"}),
            "unknown-date": EventIdentity(identity.inn, identity.event_type, None, identity.attributes),
        }
        known = [KnownEvent(key, value) for key, value in cases.items()]
        self.assertEqual(find_duplicate_keys(identity, known), {"same"})
        self.assertEqual(find_duplicate_keys(cases["unknown-date"], known), set())


class AdapterTest(unittest.TestCase):
    def test_optional_empty_gateway_values_and_explicit_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("LLM_BASE_URL=\nLLM_API_KEY=\nLLM_MODEL=\n")
            with patch.dict("os.environ", {}, clear=True), self.assertRaisesRegex(ClassificationError, "DEEPSEEK_API_KEY"):
                model_from_environment(env_file=env_file)
            env_file.write_text("LLM_BASE_URL=https://local.example/v1\nLLM_API_KEY=file\nLLM_MODEL=file\n")
            with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "env"}, clear=True):
                self.assertEqual(model_from_environment(env_file=env_file).api_key, "env")

    def test_reads_local_gateway_without_reusing_its_key_for_an_env_override(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                'LLM_BASE_URL=https://local.example/v1\nLLM_MODEL="model id"\nLLM_API_KEY=local-test\n'
            )
            with patch.dict("os.environ", {}, clear=True):
                adapter = model_from_environment(env_file=env_file)
                self.assertEqual(adapter.base_url, "https://local.example/v1")
                self.assertEqual(adapter.model, "model id")
                self.assertEqual(adapter.api_key, "local-test")
            with patch.dict("os.environ", {"LLM_BASE_URL": "https://other.example/v1"}, clear=True):
                with self.assertRaisesRegex(ClassificationError, "LLM_API_KEY"):
                    model_from_environment(env_file=env_file)

    def test_gateway_uses_its_own_key_endpoint_and_model(self):
        env = {
            "LLM_BASE_URL": "https://gateway.example/v1/",
            "LLM_API_KEY": "gateway-test",
            "LLM_MODEL": "gateway-model",
            "DEEPSEEK_API_KEY": "another-key",
        }
        body = {"choices": [{"message": {"content": '{"outcome":"uncertain"}'}}]}
        with patch.dict("os.environ", env, clear=True), patch("ml.llm_adapter.urlopen") as request:
            request.return_value = io.BytesIO(json.dumps(body).encode())
            result = classify_protocol("Текст протокола")
        sent = request.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(sent.full_url, "https://gateway.example/v1/chat/completions")
        self.assertEqual(sent.get_header("Authorization"), "Bearer gateway-test")
        self.assertEqual(payload["model"], "gateway-model")
        self.assertNotIn("thinking", payload)

    def test_does_not_send_legacy_key_to_another_gateway(self):
        env = {"LLM_BASE_URL": "https://gateway.example/v1", "DEEPSEEK_API_KEY": "legacy-test"}
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaisesRegex(ClassificationError, "LLM_API_KEY"):
                model_from_environment()

    def test_gateway_uses_configured_ca_only_for_its_https_request(self):
        env = {"LLM_BASE_URL": "https://gateway.example/v1", "LLM_API_KEY": "key",
               "LLM_MODEL": "model", "LLM_CA_FILE": "/certs/gateway.pem"}
        body = b'{"choices":[{"message":{"content":"{}"}}]}'
        with patch.dict("os.environ", env, clear=True), patch("ml.llm_adapter.ssl.create_default_context") as tls:
            with patch("ml.llm_adapter.urlopen", return_value=io.BytesIO(body)) as request:
                self.assertEqual(model_from_environment().complete_json("System", "Document"), "{}")
            tls.assert_called_once_with(cafile=env["LLM_CA_FILE"])
            self.assertIs(request.call_args.kwargs["context"], tls.return_value)

    def test_oversize_document_is_rejected_before_gateway_request(self):
        adapter = ChatCompletionsAdapter("https://gateway.example/v1", "key", "model")
        with patch("ml.llm_adapter.urlopen") as request:
            with self.assertRaises(DocumentTooLong):
                adapter.complete_json("System", "x" * (MAX_INPUT_CHARS + 1))
            request.assert_not_called()

    def test_reports_network_error_unauthorized_and_empty_response(self):
        adapter = ChatCompletionsAdapter("https://gateway.example/v1/chat/completions", "test", "gateway")
        for response, reason in (
            (URLError("offline"), "недоступен"),
            (HTTPError("https://gateway.example", 401, "invalid", hdrs=None, fp=None), "HTTP 401"),
        ):
            with self.subTest(reason=reason), patch("ml.llm_adapter.urlopen", side_effect=response):
                with self.assertRaisesRegex(ClassificationError, reason):
                    adapter.complete_json("Промпт", "Текст")
        with patch("ml.llm_adapter.urlopen", return_value=io.BytesIO(
            b'{"choices":[{"message":{"content":null}}]}',
        )) as request:
            with self.assertRaisesRegex(ClassificationError, "пустой"):
                adapter.complete_json("Промпт", "Текст")
            self.assertEqual(request.call_args.args[0].full_url, "https://gateway.example/v1/chat/completions")

    def test_gateway_error_preserves_reason_and_request_id_without_logging_credentials(self):
        key = "test-key-not-for-logs"
        adapter = ChatCompletionsAdapter("https://gateway.example/v1", key, "gateway")
        denied = HTTPError(
            "https://gateway.example/v1/chat/completions", 403, "Forbidden",
            {"x-request-id": "req-42"},
            io.BytesIO(json.dumps({
                "error": {"code": "model_access_denied", "message": f"Key {key}, Bearer separate-token\nDenied"},
            }).encode()),
        )
        with patch("ml.llm_adapter.urlopen", side_effect=denied):
            with self.assertRaises(ClassificationError) as error:
                adapter.complete_json("Промпт", "Текст")
        message = str(error.exception)
        self.assertIn("HTTP 403", message)
        self.assertIn("model_access_denied", message)
        self.assertIn("req-42", message)
        self.assertNotIn(key, message)
        self.assertNotIn("separate-token", message)
        self.assertNotIn("\n", message)
        self.assertTrue(denied.fp.closed)

    def test_html_access_denied_reports_only_page_title(self):
        adapter = ChatCompletionsAdapter("https://gateway.example/v1", "test-key", "gateway")
        html = b"<!doctype html><title>Access denied</title><body>internal diagnostic</body>"
        denied = HTTPError("https://gateway.example", 403, "Forbidden", {}, io.BytesIO(html))
        with patch("ml.llm_adapter.urlopen", side_effect=denied):
            with self.assertRaisesRegex(ClassificationError, "HTML.*Access denied") as error:
                adapter.complete_json("Промпт", "Текст")
        self.assertNotIn("internal diagnostic", str(error.exception))

    def test_validates_json_allowlist_outcome_fields_and_field_types(self):
        for body in (
            'not JSON',
            '{"outcome":"won"}',
            '{"outcome":"declared"}',
            '{"outcome":"uncertain","event_type":"branch_opened"}',
            '{"outcome":"uncertain","revision":"2"}',
            '{"outcome":"uncertain","event_date":"2026-02-30"}',
            '{"outcome":"uncertain","unknown_field":"x"}',
        ):
            with self.subTest(body=body):
                adapter = Mock()
                adapter.complete_json.return_value = body
                with self.assertRaisesRegex(ClassificationError, "не соответствует схеме"):
                    classify_protocol("Тест", adapter=adapter)
