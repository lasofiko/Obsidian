from streamlit.testing.v1 import AppTest


def test_sources_are_visible_and_citations_share_one_document_link():
    page = AppTest.from_string("""
from frontend.factscope_ai import _message
_message({
    "role": "assistant", "id": 1, "text": "Рекомендация основана на протоколе.",
    "citations": [{"source_url": "https://example.test/protocol", "name": "Итоговый протокол",
                   "quote": "Победитель указан в протоколе."}],
    "sources": [{"source_url": "https://example.test/protocol", "name": "Итоговый протокол"},
                {"name": "Подборка рекомендаций FactScope"},
                {"source_url": "javascript:alert(1)", "name": "Недопустимая ссылка"}],
})
""").run()

    assert not page.exception
    assert [(link.proto.label, link.proto.url) for link in page.get("link_button")] == [
        ("Итоговый протокол", "https://example.test/protocol"),
    ]
    assert "Подборка рекомендаций FactScope" in [item.value for item in page.text]
    assert page.expander[0].label == "Цитаты из источников · 1"
    assert not page.expander[0].proto.expanded
