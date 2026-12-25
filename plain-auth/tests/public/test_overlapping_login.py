"""Logging in while another request ends or replaces the session."""

from app.users.models import User
from plain.auth.requests import get_request_user
from plain.auth.sessions import login, update_session_auth_hash
from plain.sessions import SessionStore
from plain.sessions.models import Session
from plain.sessions.requests import set_request_session
from plain.testing import build_request, override_settings


def build_session_request(session_key):
    """A request that has loaded its session, like SessionMiddleware does."""
    request = build_request("GET", "/")
    session = SessionStore(session_key)
    assert session.model_instance
    set_request_session(request, session)
    return request, session


def test_login_works_when_the_anonymous_session_was_already_replaced() -> None:
    user = User.query.create(username="ada")
    anonymous = SessionStore()
    anonymous["cart"] = "1 book"
    anonymous.save()
    # A double-clicked login: both requests start with the same session
    first_request, first = build_session_request(anonymous.session_key)
    second_request, second = build_session_request(anonymous.session_key)

    login(first_request, user)
    login(second_request, user)

    for session in (first, second):
        assert session.save() is True
        assert SessionStore(session.session_key)["cart"] == "1 book"


def test_password_change_does_not_undo_a_logout() -> None:
    user = User.query.create(username="ada")
    anonymous = SessionStore()
    anonymous.save()

    # This app's user has no password, so another field stands in for it
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        login_request, session = build_session_request(anonymous.session_key)
        login(login_request, user)
        session.save()
        slow_request, slow = build_session_request(session.session_key)
        assert get_request_user(slow_request) == user

        session.flush()
        update_session_auth_hash(slow_request, user)

    assert slow.save() is False
    assert Session.query.count() == 0
