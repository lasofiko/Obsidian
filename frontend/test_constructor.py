from datetime import date
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from frontend.data_provider import load_data
from frontend.filters import select_data


def test_selection():
    companies, events, triggers = load_data()
    result = select_data(companies, events, triggers, {})
    assert [len(result[k]) for k in ("segment", "companies", "sales", "risks")] == [18, 11, 10, 3]
    result = select_data(companies, events, triggers, {
        "region": ["Москва", "Московская область"],
        "signal_type": ["Риски"], "min_sources": 2,
        "start": date(2026, 11, 1), "end": date(2026, 11, 30),
    })
    assert result["segment"]
    assert result["signals"]
    assert all(row["region"] in ["Москва", "Московская область"]
               and row["source_count"] >= 2 and row["signal_type"] == "Риски"
               for row in result["signals"])
    assert not select_data(companies, events, triggers, {"search": "не существует"})["segment"]
    assert len(select_data(companies, events, triggers, {"search": companies[-1]["inn"]})["segment"]) == 1
    assert not select_data(companies, events, triggers, {"search": companies[-1]["inn"]})["signals"]


def test_unique_ids():
    companies, events, triggers = load_data()
    events[0]["sources"].append({"source_id": events[0]["sources"][0]["source_id"],
                                 "url": "https://example.test/repeated"})
    result = select_data(companies + companies[:1], events, triggers + triggers[:1], {})
    assert len(result["segment"]) == 18
    assert len(result["signals"]) == 13
    assert result["signals"][0]["source_count"] == 2


def test_constructor_and_exports(monkeypatch):
    monkeypatch.setenv("FACTSCOPE_FRONTEND_MODE", "demo")
    outputs = {}

    def capture(label, data, *, file_name, **kwargs):
        outputs[file_name] = data.decode("utf-8-sig")

    with patch("streamlit.download_button", side_effect=capture):
        page = AppTest.from_file("app.py").run()
        assert not page.exception
        assert not page.metric
        page.button[0].click().run()
        assert not page.exception
        assert [m.value for m in page.metric] == ["18", "11", "10", "3"]
        assert len(page.dataframe) == 3
        assert {name: len(value.splitlines()) - 1 for name, value in outputs.items()} == {
            "segment.csv": 18, "companies_with_signals.csv": 11, "sales.csv": 10, "risks.csv": 3,
        }
        before = dict(outputs)
        page.multiselect(key="signal_type").select("Риски").run()
        assert outputs == before
        page.button[0].click().run()
        assert [m.value for m in page.metric] == ["18", "3", "0", "3"]
        assert len(outputs["sales.csv"].splitlines()) == 1
        page.button[1].click().run()
        assert page.multiselect(key="signal_type").value == []
        assert [m.value for m in page.metric] == ["18", "3", "0", "3"]
        page.text_input(key="search").set_value("не существует").run()
        page.button[0].click().run()
        assert [m.value for m in page.metric] == ["0", "0", "0", "0"]
        assert all(len(csv.splitlines()) == 1 for csv in outputs.values())
        assert not page.exception
