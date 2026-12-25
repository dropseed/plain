"""Logging in while another request ends or replaces the session.

This app's user has no password, so tests about changing one set
AUTH_USER_SESSION_HASH_FIELD to another field.
"""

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


def start_logged_in_session(user):
    request, session = build_session_request(start_session())
    login(request, user)
    session.save()
    return session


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


def test_login_starts_empty_when_the_session_was_just_ended() -> None:
    user = User.query.create(username="ada")
    session_key = start_session(cart="1 book")
    _, session = build_session_request(session_key)
    slow_request, slow = build_session_request(session_key)

    session.flush()
    login(slow_request, user)

    assert slow.save() is True
    [saved] = Session.query.all()
    assert saved.session_data["_auth_user_id"] == user.id
    assert "cart" not in saved.session_data


def test_slow_anonymous_request_does_not_undo_a_login() -> None:
    user = User.query.create(username="ada")
    session_key = start_session()
    login_request, session = build_session_request(session_key)
    _, slow = build_session_request(session_key)

    login(login_request, user)
    session.save()
    slow["cart"] = "1 book"

    assert slow.save() is False
    assert Session.query.get().session_data["_auth_user_id"] == user.id


def test_double_clicked_password_change_stays_logged_in() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)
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


def test_request_during_a_password_change_does_not_log_the_person_out() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)
        change_request, _ = build_session_request(session.session_key)
        assert get_request_user(change_request) == user
        slow_request, slow = build_session_request(session.session_key)

        user = change_username(user, "new hash")
        update_session_auth_hash(change_request, user)
        # Loaded its session before the change and its user after
        assert get_request_user(slow_request) is None

        assert slow.is_empty()
        saved = Session.query.get()
        next_request, _ = build_session_request(saved.session_key)
        assert get_request_user(next_request) == user


def test_password_change_before_anything_reads_the_user() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)
        request, changed = build_session_request(session.session_key)

        user = change_username(user, "new hash")
        update_session_auth_hash(request, user)

        next_request, _ = build_session_request(changed.session_key)
        assert get_request_user(next_request) == user


def test_password_change_ends_other_sessions() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)
        change_username(user, "new hash")

        request, other = build_session_request(session.session_key)
        assert get_request_user(request) is None

    # Nothing the person stored in it can be read with the old cookie
    assert other.is_empty()
    assert Session.query.count() == 0


def test_logging_in_again_as_the_same_user_keeps_the_key() -> None:
    """An app can call login() on each request, from a single sign-on header."""
    user = User.query.create(username="ada")
    session = start_logged_in_session(user)

    for _ in range(2):
        request, same_session = build_session_request(session.session_key)
        login(request, user)
        assert same_session.save() is True


def test_requests_sent_together_stay_logged_in_when_the_secret_key_changes() -> None:
    user = User.query.create(username="ada")
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)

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
    with override_settings(AUTH_USER_SESSION_HASH_FIELD="username"):
        session = start_logged_in_session(user)
        slow_request, slow = build_session_request(session.session_key)
        assert get_request_user(slow_request) == user

        session.flush()
        update_session_auth_hash(slow_request, user)

    assert slow.save() is False
    assert Session.query.count() == 0
