"""A session that ends while a request is using it stays ended."""

from plain.runtime import settings
from plain.sessions import SessionStore
from plain.sessions.models import Session
from plain.testing import Client, cases, override_settings

SESSION_COOKIE = settings.SESSION_COOKIE_NAME


def start_session() -> Client:
    client = Client()
    client.get("/set?value=blue")
    return client


def create_saved_store() -> SessionStore:
    store = SessionStore()
    store["value"] = "blue"
    store.save()
    return store


@cases(True, False)
def test_request_does_not_bring_back_a_session_that_ended_during_it(changes_session):
    client = start_session()

    # A request that only reads saves the session too with this setting
    with override_settings(SESSION_SAVE_EVERY_REQUEST=not changes_session):
        response = client.post(
            "/ended-during-request",
            form_data={"change": "yes" if changes_session else ""},
        )

    assert response.status_code == 200
    assert Session.query.count() == 0
    # The browser may already have a new cookie, from logging in again
    assert SESSION_COOKIE not in response.cookies


def test_save_reports_whether_the_session_was_saved():
    store = SessionStore()
    store["value"] = "blue"
    assert store.save() is True

    slow = SessionStore(store.session_key)
    slow["value"] = "green"
    assert slow.save() is True

    store.flush()
    slow["value"] = "red"
    assert slow.save() is False
    assert slow.save() is False
    assert Session.query.count() == 0


def test_session_can_be_used_again_after_flushing_it():
    store = create_saved_store()
    old_key = store.session_key

    store.flush()
    store["value"] = "green"

    assert store.save() is True
    assert store.session_key != old_key
    assert Session.query.get().session_data == {"value": "green"}


def test_cleared_session_is_saved_under_the_same_key():
    store = create_saved_store()

    store.clear()
    store["other"] = "green"

    assert store.save() is True
    session = Session.query.get()
    assert session.session_key == store.session_key
    assert session.session_data == {"other": "green"}


def test_cycling_the_key_keeps_the_row_and_ends_the_old_key():
    store = create_saved_store()
    old_key = store.session_key
    [before] = Session.query.all()
    store["unsaved"] = "green"

    assert store.cycle_key() is True

    [after] = Session.query.all()
    assert after.id == before.id
    assert after.session_data == {"value": "blue", "unsaved": "green"}
    assert after.session_key == store.session_key != old_key
    assert store["value"] == "blue"
    assert SessionStore(old_key).get("value") is None


def test_cycling_the_key_does_not_bring_back_an_ended_session():
    store = create_saved_store()
    slow = SessionStore(store.session_key)
    assert slow["value"] == "blue"

    store.flush()

    assert slow.cycle_key() is False
    assert slow.save() is False
    assert Session.query.count() == 0


def test_cycling_the_key_of_a_new_session_creates_it():
    store = SessionStore()
    store["value"] = "blue"

    assert store.cycle_key() is True

    assert Session.query.get().session_data == {"value": "blue"}


def test_flushing_ends_a_session_whose_key_another_request_changed():
    store = create_saved_store()
    logout = SessionStore(store.session_key)
    assert logout["value"] == "blue"

    store.cycle_key()
    logout.flush()

    assert Session.query.count() == 0
    assert store.save() is False


def test_session_deleted_through_its_model_can_be_flushed():
    store = create_saved_store()
    store.model_instance.delete()

    store.flush()

    assert Session.query.count() == 0


def test_flushing_a_cleared_session_deletes_the_row():
    store = create_saved_store()

    # Cleared before anything has been read from it
    unread_store = SessionStore(store.session_key)
    unread_store.clear()
    unread_store.flush()

    assert Session.query.count() == 0
