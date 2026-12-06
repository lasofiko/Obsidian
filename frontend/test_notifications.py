from streamlit.testing.v1 import AppTest

from frontend.data_provider import Notification
from frontend import notifications


def test_inbox_reads_history_and_opens_event(monkeypatch):
    notices = [
        Notification(id=i, kind="published", event_id=f"id-{i}",
                     payload={"company_name": f"Компания {i}", "description": "Полное описание события."})
        for i in range(1, 103)
    ]
    notices.append(Notification(id=103, kind="cancelled", event_id="id-1", payload={"reason": "Протокол отменён."}))
    requests = []

    def history(after):
        requests.append(after)
        return [notice for notice in notices if notice.id > after][:100]

    monkeypatch.setattr(notifications, "load_notifications", history)
    app = AppTest.from_string("from frontend.notifications import notification_panel\nnotification_panel()").run()
    assert requests == [0, 100]
    assert not app.exception
    assert not app.button

    app.session_state[notifications.INBOX_KEY] = True
    app.run()
    app.button(key="notification_unread_103").click().run()
    assert "Протокол отменён." in [entry.value for entry in app.text]
    assert "Карточка снята с публикации." in [entry.value for entry in app.caption]
    assert all(button.key != "notification_open_event" for button in app.button)
    app.button(key="notification_back").click().run()
    assert app.button(key="notification_read_103").label.endswith("Компания 1")

    app.button(key="notification_older").click().run()
    app.button(key="notification_unread_95").click().run()
    assert "Полное описание события." in [entry.value for entry in app.text]
    app.query_params["assistant"] = "1"
    app.query_params["program"] = "old-program"
    app.button(key="notification_open_event").click().run()
    assert not app.exception
    assert app.query_params == {"page": "feed", "selected": "event:id-95"}
    assert app.session_state["studio_notice_event_link"]
    assert not app.session_state[notifications.INBOX_KEY]
