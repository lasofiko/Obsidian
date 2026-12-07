from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from frontend import assistant_data


def test_assistant_renders_real_table_and_chart_for_recommendations(monkeypatch):
    rows = [
        {"company_name": "Компания А", "company_id": "1234567890", "region": "Москва", "score": 82,
         "summary": {"event_type": "production_expansion", "status": "verified"}},
        {"company_name": 'Компания <script>Б</script>', "company_id": "0123456789", "score": None,
         "summary": {"event_type": "production_expansion", "status": "verified"}},
    ]

    def api(path, *, params, token):
        assert path == "/api/recommendations"
        assert params["limit"] == 20
        assert token == "manager"
        return {"items": rows, "total": 30, "as_of": "2026-12-06"}

    monkeypatch.setattr(assistant_data, "recommendation_api", api)
    page = AppTest.from_string("""
from frontend.assistant_data import make_data_reply, render_data_artifact
table = make_data_reply("Покажи таблицу рекомендаций", {}, token="manager")
chart = make_data_reply("Построй диаграмму рекомендаций по типам событий", {}, token="manager")
render_data_artifact(table["artifact"], key="table")
render_data_artifact(chart["artifact"], key="chart")
""").run()

    assert not page.exception
    table, groups = [BeautifulSoup(element.proto.body, "html.parser") for element in page.get("html")]
    assert [row.select("td")[1].get_text() for row in table.select("tbody tr")] == ["1234567890", "0123456789"]
    assert table.select("tbody tr")[1].select("td")[4].get_text() == "—"
    assert table.select_one("[role=region][tabindex='0']")
    assert not table.select_one("script")
    assert "<script>Б</script>" in table.select("tbody tr")[1].select("td")[0].get_text()
    assert page.get("vega_lite_chart")
    assert [cell.get_text() for cell in groups.select("td")] == ["Расширение производства", "2"]
    chart = assistant_data.make_data_reply("Диаграмма по регионам", {}, token="manager")
    assert "2 из 30" in chart["text"] and "1 из 2" in chart["text"] and "06.12.2026" in chart["text"]
    assert chart["sources"] == [{"name": "Подборка рекомендаций FactScope"}]


def test_empty_recommendations_explain_where_to_find_events(monkeypatch):
    def api(path, *, params, token):
        assert path == "/api/recommendations"
        return {"items": [], "total": 0}

    monkeypatch.setattr(assistant_data, "recommendation_api", api)
    reply = assistant_data.make_data_reply("Покажи таблицу рекомендаций", {})

    assert "нет активных коммерческих рекомендаций" in reply["text"]
    assert "«Лента»" in reply["text"]
    assert "artifact" not in reply


def test_factual_event_reports_products_as_rule_matches():
    context = {
        "event_id": "event", "company_name": "Компания А", "events": [{
            "status": "ok", "triggers": [{"type": "product", "product": "Кредит"}],
            "evidence": [{"url": "https://example.test/record"}],
        }],
    }
    table = assistant_data.make_data_reply("Покажи таблицу событий", context)["artifact"]
    assert table["rows"][0]["Продукт по правилу"] == "Кредит"
    chart = assistant_data.make_data_reply("Построй диаграмму по продуктам", context)["artifact"]
    assert chart["rows"] == [{"Продукт по правилу": "Кредит", "Событий": 1}]


def test_assistant_groups_card_follow_up_and_preserves_blocked_status():
    context = {
        "company_name": "Компания А", "inn": "1234567890", "hold": True,
        "events": [{
            "status": "ok", "eligible": True,
            "summary": {"event_date": "2026-12-01", "region": "Москва"},
            "triggers": [{"type": "product", "rule_id": "credit", "product_id": "credit",
                          "product": "Кредит"}],
            "active_products": ["credit"], "evidence": [{"url": "https://example.test/record"}],
        }],
    }
    chart = assistant_data.make_data_reply("Построй диаграмму по статусам", context)["artifact"]
    assert chart["rows"] == [{"Статус": "Подтверждено", "Событий": 1}]
    follow_up = assistant_data.make_data_reply("А по месяцам?", context, previous=chart)["artifact"]
    assert follow_up["kind"] == "chart"
    assert follow_up["rows"] == [{"Месяц": "2026-12", "Событий": 1}]

    table = assistant_data.make_data_reply("Покажи таблицу событий", context)["artifact"]
    assert table["rows"][0]["Банковский продукт"] is None
    assert table["rows"][0]["Источник"] == "https://example.test/record"
    assert table["rows"][0]["Дата события"] == "01.12.2026"
    assert table["rows"][0]["Регион"] == "Москва"
    assert assistant_data.make_data_reply("А по регионам?", context, previous=chart)["artifact"]["rows"] == [
        {"Регион": "Москва", "Событий": 1},
    ]
    assert "artifact" not in assistant_data.make_data_reply("Покажи таблицу по 0000000000", context)
    assert assistant_data.make_data_reply("Почему сработало правило?", context) is None


def test_assistant_table_escapes_link_and_rejects_non_web_url():
    page = AppTest.from_string("""
from frontend.assistant_data import render_data_artifact
render_data_artifact({
    "kind": "table", "title": "События", "rows": [
        {"Источник": "https://example.test/record?a=1&b=2"},
        {"Источник": "javascript:alert(1)"}
    ]
}, key="table")
""").run()
    assert not page.exception
    table = BeautifulSoup(page.get("html")[0].proto.body, "html.parser")
    assert len(links := table.select("a")) == 1
    assert links[0]["href"] == "https://example.test/record?a=1&b=2"
    assert "noopener" in links[0]["rel"]


def test_assistant_attributes_chart_to_included_events_only():
    url = "https://example.test/protocol"
    quote = "Победитель указан в протоколе."
    context = {
        "company_name": "Компания А",
        "events": [
            {"region": "Москва", "evidence": [{"url": url}, {"url": "javascript:alert(1)"}]},
            {"region": "Москва", "evidence": [{"url": url, "source_name": "ЕИС",
                                              "fragments": [{"quote": quote}]}]},
            {"evidence": [{"source_url": "https://example.test/unclassified",
                           "name": "Реестр", "quote": "Регион отсутствует."}]},
        ],
    }

    chart = assistant_data.make_data_reply("Диаграмма по регионам", context)
    assert chart["artifact"]["rows"] == [{"Регион": "Москва", "Событий": 2}]
    assert chart["sources"] == [{"name": "ЕИС", "source_url": url, "quote": quote}]

    table = assistant_data.make_data_reply("Таблица событий", context)
    assert [source["source_url"] for source in table["sources"]] == [
        url, "https://example.test/unclassified",
    ]
