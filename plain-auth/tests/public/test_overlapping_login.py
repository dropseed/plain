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


def change_username(user, username):
    User.query.filter(id=user.id).update(username=username)
    return User.query.get(user.id)


def start_session(**data):
    session = SessionStore()
    session.update(data)
    session.save()
    return session.session_key


def test_double_clicked_login_works_and_keeps_the_session_data() -> None:
    user = User.query.create(username="ada")
    session_key = start_session(cart="1 book")
    first_request, _ = build_session_request(session_key)
    second_request, second = build_session_request(session_key)

    login(first_request, user)
    login(second_request, user)

    # The browser shows the second response
    assert second.save() is True
    [session] = Session.query.all()
    assert session.session_key == second.session_key
    assert session.session_data["cart"] == "1 book"
    assert session.session_data["_auth_user_id"] == user.id


def test_login_works_when_the_same_users_session_was_just_ended() -> None:
    user = User.query.create(username="ada")
    request, session = build_session_request(start_session())
    login(request, user)
    session.save()
    slow_request, slow = build_session_request(session.session_key)

    session.flush()
    login(slow_request, user)

    assert slow.save() is True
    assert SessionStore(slow.session_key)["_auth_user_id"] == user.id


def test_double_clicked_password_change_stays_logged_in() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        request, session = build_session_request(start_session())
        login(request, user)
        session.save()
        first_request, first = build_session_request(session.session_key)
        second_request, second = build_session_request(session.session_key)
        assert get_request_user(first_request) == get_request_user(second_request)

        # Each one hashes the password with its own salt
        user = change_username(user, "hash 1")
        update_session_auth_hash(first_request, user)
        first.save()
        user = change_username(user, "hash 2")
        update_session_auth_hash(second_request, user)
        second.save()

        next_request, _ = build_session_request(second.session_key)
        assert get_request_user(next_request) == user


def test_requests_sent_together_stay_logged_in_when_the_secret_key_changes() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        request, session = build_session_request(start_session())
        login(request, user)
        session.save()

        with override_settings(SECRET_KEY="new", SECRET_KEY_FALLBACKS=["test"]):
            for _ in range(2):
                request, same_session = build_session_request(session.session_key)
                assert get_request_user(request) == user
                assert same_session.save() is True

        # Signed with the new key, so the old one can be removed
        with override_settings(SECRET_KEY="new", SECRET_KEY_FALLBACKS=[]):
            request, _ = build_session_request(session.session_key)
            assert get_request_user(request) == user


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
