"""Who a challenge can be used by, without the checks that come after it."""

from app.users.models import User
from plain.passkeys import PasskeyError
from plain.passkeys.challenges import save_challenge, take_challenge
from plain.sessions import SessionStore
from plain.sessions.requests import set_request_session
from plain.testing import build_request, raises


def test_challenge_only_counts_for_its_purpose_and_user():
    request = build_request("GET", "/")
    set_request_session(request, SessionStore())
    user = User.query.create(email="user@example.com")
    other = User.query.create(email="other@example.com")
    state = {"challenge": "abc"}

    save_challenge(request, purpose="register", user=user, state=state)
    assert take_challenge(request, purpose="register", user=user) == state

    save_challenge(request, purpose="register", user=user, state=state)
    with raises(PasskeyError):
        take_challenge(request, purpose="confirm", user=user)

    save_challenge(request, purpose="register", user=user, state=state)
    with raises(PasskeyError):
        take_challenge(request, purpose="register", user=other)
