"""Explicit examples of all agreed trigger situations; no live data or model calls."""
from datetime import date

import pytest

from backend.models.contracts import Candidate
from backend.rules import Catalog, load_catalog, triggers_for
from backend.signal_inputs import OfficialSignal, extract_signal, financial_features
from ml.entity_resolver import RegistryCompany, RegistryIndex
from shared.contracts import RawRecord

CATALOG = load_catalog()
RULES = {rule.id: rule for rule in CATALOG.rules}
EXAMPLES = [
    ("tender_winner_credit", "Компания победила в строительном тендере"),
    ("court_debt_review", "Суд взыскал долг"),
    ("business_opening_credit", "Компания открыла предприятие"),
    ("production_launch_leasing", "Компания запустила производство"),
    ("production_expansion_credit", "Компания расширила производство"),
    ("new_sales_channel_acquiring", "Компания запустила новый канал продаж"),
    ("large_contract_working_capital", "Компания заключила крупный контракт"),
    ("tender_won_credit", "Компания победила в тендере"),
    ("funding_received_cofinancing", "Компания получила финансирование"),
    ("industry_support_financing", "Начался отбор по отраслевой программе"),
    ("foreign_trade_payments", "Компания начала экспорт"),
    ("hiring_growth_payroll", "Компания расширила штат"),
    ("corporate_restructuring_review", "Компания реорганизована"),
    ("tax_issue_review", "Компании доначислен налог"),
    ("first_procurement_participation", "Компания впервые подала заявку на закупку"),
    ("secured_tender_application", "Компания подала заявку на тендер с обеспечением заявки"),
    ("secured_tender_win", "Компания признана победителем, требуется обеспечение исполнения контракта"),
    ("contract_without_advance", "Компания заключила контракт без авансирования"),
    ("advance_return_security", "Компания заключила контракт с обеспечением возврата аванса"),
    ("multiple_tender_wins", "Компания победила в нескольких тендерах"),
    ("contract_amount_increase", "Компания подписала дополнительное соглашение об увеличении суммы действующего контракта"),
    ("warranty_after_completion", "Компания завершила работы, предусмотрены гарантийные обязательства"),
    ("long_term_contract", "Компания заключила долгосрочный контракт"),
    ("deferred_payment_contract", "Компания заключила контракт с отсрочкой оплаты после поставки"),
    ("company_registration", "Компания зарегистрирована в ЕГРЮЛ"),
    ("branch_opening", "Компания открыла филиал"),
    ("new_region", "Компания вышла в новый регион"),
    ("store_opening", "Компания открыла новую торговую точку"),
    ("warehouse_opening", "Компания открыла новый склад"),
    ("office_construction", "Компания начала строительство нового офисного здания"),
    ("commercial_property_purchase", "Компания приобрела коммерческую недвижимость"),
    ("business_acquisition", "Компания приобрела действующий бизнес"),
    ("franchise_launch", "Компания открыла точку по франшизе"),
    ("new_product_line", "Компания запустила новую товарную линейку"),
    ("production_modernization", "Компания модернизировала производство"),
    ("equipment_purchase", "Компания закупила новое оборудование"),
    ("vehicle_fleet_expansion", "Компания расширила автопарк"),
    ("construction_machinery", "Компания приобрела строительную спецтехнику"),
    ("production_automation", "Компания автоматизировала производственные процессы"),
    ("production_complex", "Компания начала строительство производственного комплекса"),
    ("logistics_center", "Компания запустила логистический центр"),
    ("domestic_equipment", "Компания перешла на отечественное оборудование"),
    ("online_store", "Компания запустила интернет-магазин"),
    ("marketplace_entry", "Компания вышла на маркетплейс"),
    ("pickup_point_opening", "Компания открыла пункт выдачи заказов"),
    ("pickup_network", "Компания запустила сеть пунктов выдачи заказов"),
    ("retail_chain_contract", "Компания заключила договор с крупной торговой сетью с отсрочкой платежа"),
    ("delivery_launch", "Компания запустила собственный сервис доставки"),
    ("seasonal_sales", "Компания начала закупку товара для сезонного увеличения продаж"),
    ("revenue_growth", "Сопоставимая отчётность подтверждает рост выручки"),
    ("profit_growth", "Сопоставимая отчётность подтверждает рост чистой прибыли и свободные средства"),
    ("receivables_growth", "Сопоставимая отчётность подтверждает рост дебиторской задолженности"),
    ("inventory_growth", "Сопоставимая отчётность подтверждает рост товарных запасов"),
    ("raw_material_cost_growth", "Отчётность подтверждает рост затрат на закупку сырья"),
    ("cash_gap", "Подтверждён краткосрочный кассовый разрыв"),
    ("free_cash_accumulation", "Подтверждено накопление свободных денежных средств"),
    ("export_start", "Компания начала экспорт продукции"),
    ("import_start", "Компания начала импорт товаров"),
    ("foreign_supplier_contract", "Компания заключила договор с иностранным поставщиком"),
    ("foreign_market_entry", "Компания вышла на новый зарубежный рынок"),
    ("bankruptcy_filing", "Подано заявление о банкротстве компании"),
    ("supplier_registry_entry", "Компания включена в реестр недобросовестных поставщиков"),
    ("revenue_decline", "Сопоставимая отчётность подтверждает снижение выручки"),
    ("major_contract_termination", "Компания расторгла крупный контракт"),
    ("delivered_supply_factoring", "Компания отгрузила товар, покупатель принял поставку с отсрочкой оплаты"),
    ("customs_payment_security", "Компания подала таможенную декларацию. Требуется обеспечение уплаты таможенных платежей"),
    ("early_vat_refund_security", "Компания подала заявление на возмещение НДС в заявительном порядке. Требуется банковская гарантия"),
    ("business_loan_refinancing_request", "Компания объявила отбор банка для рефинансирования действующего бизнес-кредита"),
    ("domestic_contract_letter_of_credit", "Компания подписала внутрироссийский договор. Расчёт через аккредитив. Требуется открыть аккредитив"),
    ("paid_mobile_app_acquiring", "Компания запустила мобильное приложение для платных заказов и ищет способ встроить оплату"),
    ("social_sales_payment_links", "Компания начала продажи через мессенджеры. Нужна дистанционная оплата"),
    ("contract_guarantee_extension", "Подписано дополнительное соглашение. Срок исполнения контракта продлён. Требуется продлить гарантию исполнения"),
    ("contract_guarantee_amount_increase", "Подписано дополнительное соглашение. Размер обеспечения исполнения увеличен. Сумма действующей гарантии недостаточна"),
    ("contract_banking_support_required", "Подписан контракт. Требуется банковское сопровождение"),
]


def test_catalog_is_complete():
    assert len(RULES) == len(EXAMPLES)
    assert set(RULES) == {key for key, _ in EXAMPLES}


@pytest.mark.parametrize("rule_id,evidence", EXAMPLES, ids=[key for key, _ in EXAMPLES])
@pytest.mark.parametrize("scenario", ["positive", "negative", "ambiguous"])
def test_recognition(rule_id, evidence, scenario):
    rule = RULES[rule_id]
    features = {key: True for key in rule.required_features}
    if scenario == "negative":
        evidence = "Компания опубликовала общую справочную информацию"
        features = {}
    elif scenario == "ambiguous":
        evidence = "Компания планирует действие. " + evidence
    channel = rule.sources[0] if rule.event_type == "procurement_contract_terms" else (
        "official_export" if rule.required_features else "news")
    candidate = Candidate(status="verified", reason="Проверка", event_key="test",
                          event_type=rule.event_type, inn="6163219921",
                          company_name="ООО Пример", description=evidence, evidence=evidence,
                          attributes={"channel": channel, **features})
    ids = {key for trigger in triggers_for(candidate, CATALOG.rules) for key in trigger.matched_rule_ids}
    assert (rule_id in ids) == (scenario == "positive" and rule.support != "data_required")


@pytest.mark.parametrize("mutation", ["duplicate", "unknown_product", "unknown_event", "bad_feature", "bad_priority", "contradiction"])
def test_invalid_catalog(mutation):
    data = CATALOG.model_dump()
    first = data["rules"][0]
    if mutation == "duplicate":
        data["rules"].append(first)
    elif mutation == "unknown_product":
        first["product_id"] = "missing"
    elif mutation == "unknown_event":
        first["event_type"] = "missing"
    elif mutation == "bad_feature":
        first["required_features"] = ["missing"]
    elif mutation == "bad_priority":
        first["priority"] = "urgent"
    else:
        first["excluded"] = first["patterns"]
    with pytest.raises(ValueError):
        Catalog.model_validate(data)


def test_same_product_is_not_duplicated_and_extra_is_conditional():
    candidate = Candidate(status="verified", reason="test", event_key="test",
                          event_type="large_contract_signed", inn="6163219921", company_name="ООО Пример",
                          description="Контракт", evidence="Компания заключила контракт с отсрочкой оплаты после поставки.",
                          attributes={"channel": "news"})
    triggers = triggers_for(candidate, CATALOG.rules)
    all_products = [p for t in triggers for p in [t.product_id, *(r.product_id for r in t.additional)]]
    assert all_products.count("factoring") == 1
    assert "performance_guarantee" not in all_products
    assert "deferred_payment_contract" in {r for t in triggers for r in t.matched_rule_ids}


@pytest.mark.parametrize("event_type,evidence,forbidden", [
    ("construction_tender_won", "Компания победила в тендере, обеспечение исполнения не требуется.", "performance_guarantee"),
    ("large_contract_signed", "Компания заключила контракт, отсрочка оплаты не предусмотрена.", "factoring"),
])
def test_explicit_waiver_prevents_conditional_product(event_type, evidence, forbidden):
    candidate = Candidate(status="verified", reason="test", event_key="test", event_type=event_type,
                          inn="6163219921", company_name="ООО Пример", description=evidence, evidence=evidence)
    products = {p for trigger in triggers_for(candidate, CATALOG.rules)
                for p in [trigger.product_id, *(r.product_id for r in trigger.additional)]}
    assert products and forbidden not in products


@pytest.mark.parametrize("old,new,expected", [(100, 130, True), (100, 101, False), (0, 100, False), (-10, 100, False)])
def test_financial_comparisons(old, new, expected):
    signal = OfficialSignal(kind="financial_statement", company_name="ООО Пример", inn="6163219921",
                            event_date=date(2025, 12, 31),
                            evidence=f"Выручка 2024: {old}; Выручка 2025: {new}",
                            current={"year": 2025, "unit": "RUB", "values": {"revenue": new}},
                            previous={"year": 2024, "unit": "RUB", "values": {"revenue": old}})
    assert financial_features(signal, CATALOG.financial_thresholds).get("revenue_growth", False) is expected


def test_registration_official_input_and_registry():
    quote = "ООО Пример, ИНН 6163219921 зарегистрирована в ЕГРЮЛ 2026-01-15."
    record = RawRecord(source="ЕГРЮЛ", source_url="https://egrul.nalog.ru/", source_record_id="1", text=quote,
                       metadata={"document_type": "structured_signal", "signal": {
                           "kind": "company_registration", "company_name": "ООО Пример",
                           "inn": "6163219921", "event_date": "2026-01-15", "evidence": quote}})
    registry = RegistryIndex([RegistryCompany("6163219921", "ООО Пример")])
    result = extract_signal(record, registry, today=date(2026, 2, 1))
    assert result.status == "verified", result.reason
    assert any("company_registration" in t.matched_rule_ids for t in triggers_for(result, CATALOG.rules))
    assert extract_signal(record, RegistryIndex([]), today=date(2026, 2, 1)).status == "unverified"


def test_bankruptcy_risk_hold():
    from backend.repositories.risk_context import enrich_events

    class Connection:
        def exec_driver_sql(self, *_):
            class Result:
                def all(self):
                    return [("6163219921", {"type": "risk", "risk_hold": True, "situation": "Банкротство"})]
            return Result()

    event = {"inn": "6163219921", "triggers": [{"type": "product", "product": "Кредит", "credit": True,
                                              "additional": [{"product": "РКО", "credit": False}]}]}
    enriched, = enrich_events(Connection(), [event])
    assert enriched["triggers"][0]["blocked"]
    assert not enriched["triggers"][0]["additional"][0]["blocked"]
    assert enriched["risk_review"] == ["Банкротство"]
    assert "blocked" not in event["triggers"][0]


@pytest.mark.parametrize("event_type,stage,quote,role,expected_rule", [
    ("production_expansion", "completed", "расширила автопарк", "main_company", "vehicle_fleet_expansion"),
    ("production_expansion", "planned", "планирует расширить автопарк", "main_company", None),
    ("production_expansion", "completed", "не расширила автопарк", "main_company", None),
    ("production_expansion", "completed", "расширила автопарк", "customer", None),
    ("production_expansion", "completed", "ООО «Другая» расширила автопарк", "main_company", None),
    ("deferred_supply_delivered", "completed", "отгрузила товар, покупатель принял поставку с отсрочкой оплаты",
     "supplier", "delivered_supply_factoring"),
    ("deferred_supply_delivered", "completed", "отгрузила товар, покупатель принял поставку с отсрочкой оплаты. Оплата получена",
     "supplier", None),
    ("deferred_supply_delivered", "completed", "отгрузила товар с отсрочкой оплаты",
     "supplier", None),
    ("customs_security_required", "in_progress", "оформляет товар. Требуется обеспечение таможенных платежей",
     "main_company", "customs_payment_security"),
    ("customs_security_required", "in_progress", "оформляет товар. Требуется обеспечение таможенных платежей. Обеспечение уже предоставлено",
     "main_company", None),
    ("vat_refund_requested", "completed", "подала заявление на возмещение НДС в заявительном порядке. Требуется банковская гарантия",
     "main_company", "early_vat_refund_security"),
    ("vat_refund_requested", "completed", "подала заявление на возмещение НДС в заявительном порядке. Банковская гарантия не требуется",
     "main_company", None),
    ("vat_refund_requested", "completed", "подала заявление на возмещение НДС в заявительном порядке. Требуется банковская гарантия. Банк выдал гарантию",
     "main_company", None),
    ("business_loan_refinancing", "in_progress", "объявила отбор банка для рефинансирования действующего бизнес-кредита",
     "main_company", "business_loan_refinancing_request"),
    ("business_loan_refinancing", "in_progress", "объявила отбор банка для рефинансирования действующего кредита. Отбор завершён",
     "main_company", None),
    ("domestic_letter_of_credit_required", "completed", "подписала внутрироссийский договор. Расчёт через аккредитив. Требуется открыть аккредитив",
     "supplier", "domestic_contract_letter_of_credit"),
    ("domestic_letter_of_credit_required", "completed", "подписала внутрироссийский договор. Расчёт через аккредитив. Аккредитив уже открыт",
     "supplier", None),
    ("paid_mobile_app_launched", "completed", "запустила мобильное приложение для платных заказов и ищет способ встроить оплату",
     "main_company", "paid_mobile_app_acquiring"),
    ("paid_mobile_app_launched", "completed", "запустила мобильное приложение для платных заказов. Эквайринг уже подключён",
     "main_company", None),
    ("social_sales_launched", "completed", "начала продажи через мессенджеры. Нужна дистанционная оплата",
     "main_company", "social_sales_payment_links"),
    ("social_sales_launched", "completed", "начала рекламу через мессенджеры. Нужна дистанционная оплата",
     "main_company", None),
])
def test_archived_news_verified_pipeline(event_type, stage, quote, role, expected_rule, tmp_path):
    import json

    from backend.models.contracts import RawDocument
    from backend.pipeline import build_event
    from backend.signal_inputs import news_records
    from ml.news_parser import NewsResult

    name = "ООО «Пример»"
    evidence = f"{name}, ИНН 6163219921, 2026-01-15: {quote}."
    doc = RawDocument(document_id="news", source={"name": "Новости", "url": "https://example.org/news/1"},
                      text=evidence)
    parsed = NewsResult.model_validate_json(json.dumps({
        "document_id": doc.document_id, "source": doc.source.model_dump(mode="json"),
        "status": "extracted", "diagnostics": [], "events": [{
            "event_type": event_type, "stage": stage, "scope": "company",
            "company_name": name, "company_role": role, "inn": "6163219921",
            "event_date": "2026-01-15", "description": quote, "evidence": evidence
        }]}))
    raw_path, result_path = tmp_path / "news.jsonl", tmp_path / "results.jsonl"
    raw_path.write_text(doc.model_dump_json() + "\n")
    result_path.write_text(parsed.model_dump_json() + "\n")
    record, = news_records(raw_path, result_path)
    registry = RegistryIndex([RegistryCompany("6163219921", name)])
    candidate = extract_signal(record, registry, today=date(2026, 2, 1))
    published = build_event(doc, candidate, CATALOG.rules)
    assert bool(published) == bool(expected_rule)
    if published:
        assert any(expected_rule in t.matched_rule_ids for t in published.triggers)
        assert published.inn == "6163219921" and published.sources == [doc.source]
        assert candidate.publication_evidence(doc.source.url)[0]["quote"] == evidence
        assert extract_signal(record, RegistryIndex([]), today=date(2026, 2, 1)).status == "unverified"


def test_catalog_api_without_database():
    from fastapi.testclient import TestClient
    from backend.main import app

    response = TestClient(app).get("/api/trigger-catalog")
    assert response.status_code == 200
    assert {rule["id"] for rule in response.json()["rules"]} == set(RULES)


def test_synthetic_contract_documents_match_five_terms_and_keep_the_same_keys_on_update():
    from backend.pipeline import build_event
    from backend.processing import legacy_document
    from backend.registry_demo import contract_examples

    args = ("6163219921", "ООО Пример")
    day = date(2026, 12, 6)
    opened = list(contract_examples(*args, closed=False, today=day))
    closed = list(contract_examples(*args, closed=True, today=day))
    expected = [
        {"advance_return_security", "contract_banking_support_required"},
        {"warranty_after_completion"},
        {"contract_guarantee_extension", "contract_guarantee_amount_increase"},
    ]
    for (record, candidate), (updated_record, updated_candidate), rule_ids in zip(opened, closed, expected, strict=True):
        doc = legacy_document(record)
        assert candidate.evidence_matches(doc) and candidate.attributes["demo"]
        event = build_event(doc, candidate, CATALOG.rules)
        assert {rule_id for trigger in event.triggers for rule_id in trigger.matched_rule_ids} == rule_ids
        assert len({trigger.product_id for trigger in event.triggers}) == len(event.triggers)
        assert updated_candidate.event_key == candidate.event_key
        assert updated_candidate.revision > candidate.revision
        assert build_event(legacy_document(updated_record), updated_candidate, CATALOG.rules) is None
        without_channel = candidate.model_copy(update={"attributes": {}})
        assert build_event(doc, without_channel, CATALOG.rules) is None


def test_worker_discovers_existing_news_archive(tmp_path, monkeypatch):
    from backend.signal_inputs import configured_inputs
    from backend.models.contracts import RawDocument
    from ml.news_parser import NewsResult

    for key in ("NEWS_INPUT_FILE", "NEWS_RESULTS_FILE", "OFFICIAL_SIGNALS_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NEWS_ARCHIVE_AUTO", "1")
    monkeypatch.setenv("SIGNAL_INPUT_DIR", str(tmp_path))
    assert list(configured_inputs()) == []
    quote = "ООО Пример, ИНН 6163219921, 2026-01-15 расширила автопарк."
    doc = RawDocument(document_id="existing", source={"name": "Новости", "url": "https://example.org/1"},
                      text=quote)
    parsed = NewsResult.model_validate_json(__import__("json").dumps({
        "document_id": "existing", "source": doc.source.model_dump(mode="json"),
        "status": "extracted", "diagnostics": [], "events": [{
            "event_type": "production_expansion", "stage": "completed", "scope": "company",
            "company_name": "ООО Пример", "company_role": "main_company", "inn": "6163219921",
            "event_date": "2026-01-15", "description": quote, "evidence": quote
        }]}))
    raw = tmp_path / "news.jsonl"
    result = tmp_path / "news-events.jsonl"
    raw.write_text(doc.model_dump_json() + "\n")
    assert list(configured_inputs()) == []
    result.write_text(parsed.model_dump_json() + "\n")
    source, = configured_inputs()
    record, = source()
    assert record.text == quote and record.metadata["document_type"] == "news_event"
    assert record.source_record_id == next(iter(source())).source_record_id
    # A scheduled parser may still be appending its next line.
    with result.open("a", encoding="utf-8") as file:
        file.write('{"document_id":')
    assert next(iter(source())).source_record_id == record.source_record_id
    assert len(list(source())) == 1
    monkeypatch.setenv("NEWS_ARCHIVE_AUTO", "0")
    assert list(configured_inputs()) == []
    monkeypatch.setenv("NEWS_INPUT_FILE", str(raw))
    monkeypatch.setenv("NEWS_RESULTS_FILE", str(result))
    explicit, = configured_inputs()
    assert next(iter(explicit())).source_record_id == record.source_record_id


@pytest.mark.parametrize("role,expected", [("Должник", True), ("Кредитор", False)])
def test_bankruptcy_requires_debtor_identity(role, expected):
    evidence = f"{role}: ООО Пример, ИНН 6163219921, 2026-01-15: подано заявление о банкротстве."
    raw = RawRecord(source="ЕФРСБ", source_url="https://fedresurs.ru/message/test",
                    source_record_id="bankruptcy", text=evidence,
                    metadata={"document_type": "structured_signal", "signal": {
                        "kind": "bankruptcy_filing", "company_name": "ООО Пример",
                        "inn": "6163219921", "event_date": "2026-01-15", "evidence": evidence}})
    registry = RegistryIndex([RegistryCompany("6163219921", "ООО Пример")])
    candidate = extract_signal(raw, registry, today=date(2026, 2, 1))
    assert any(t.risk_hold for t in triggers_for(candidate, CATALOG.rules)) == expected

