"""Behavior regression baseline — plain.passwords authentication views.

Drives login / signup / forgot-password / reset-via-token / change-password
end-to-end through ``plain.testing.Client``. Assertions cover only what a browser
observes — HTTP status, redirect targets, login state (probed via the
login-gated ``/whoami`` view), database rows, and sent email.
"""

import re

from app.users.models import User
from plain.auth.testing import login_client
from plain.email.testing import outbox
from plain.testing import Client, override_settings

# Passwords chosen to satisfy PasswordField's default validators
# (minimum length, not a common password, not entirely numeric).
OLD_PASSWORD = "sunflower-old-1"
NEW_PASSWORD = "moonlight-new-2"
WRONG_PASSWORD = "incorrect-pw-9"


def make_user(email: str = "person@example.com", password: str = OLD_PASSWORD) -> User:
    return User.query.create(email=email, password=password)


def is_logged_in(client: Client) -> bool:
    """Whether the client's current session authenticates the /whoami view."""
    return client.get("/whoami").status_code == 200


def password_works(email: str, password: str) -> bool:
    """Whether a fresh login with these credentials is accepted."""
    response = Client().post("/login", form_data={"email": email, "password": password})
    return response.status_code == 302


# Login
def test_login_page_renders():
    response = Client().get("/login")

    assert response.status_code == 200
    assert 'name="email"' in response.text


def test_login_valid_credentials_log_in_and_redirect():
    make_user(email="login-ok@example.com")
    client = Client()

    response = client.post(
        "/login",
        form_data={"email": "login-ok@example.com", "password": OLD_PASSWORD},
    )

    assert response.status_code == 302
    assert response.redirect_to == "/done"
    assert is_logged_in(client)


def test_login_wrong_password_is_rejected():
    make_user(email="login-bad@example.com")
    client = Client()

    response = client.post(
        "/login",
        form_data={"email": "login-bad@example.com", "password": WRONG_PASSWORD},
    )

    assert response.status_code == 200
    assert "form-error" in response.text
    assert not is_logged_in(client)


def test_login_unknown_email_is_rejected():
    client = Client()

    response = client.post(
        "/login",
        form_data={"email": "nobody@example.com", "password": OLD_PASSWORD},
    )

    assert response.status_code == 200
    assert "form-error" in response.text
    assert not is_logged_in(client)


# Signup
def test_valid_signup_creates_user_and_redirects():
    client = Client()

    response = client.post(
        "/signup",
        form_data={
            "email": "new@example.com",
            "password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
        },
    )

    assert response.status_code == 302
    assert User.query.filter(email="new@example.com").exists()


def test_signup_password_mismatch_creates_no_user():
    client = Client()

    response = client.post(
        "/signup",
        form_data={
            "email": "mismatch@example.com",
            "password": NEW_PASSWORD,
            "confirm_password": WRONG_PASSWORD,
        },
    )

    assert response.status_code == 200
    assert "form-error" in response.text
    assert not User.query.filter(email="mismatch@example.com").exists()


# Forgot password
def test_forgot_password_known_email_sends_reset_email():
    make_user(email="known@example.com")
    client = Client()

    response = client.post("/forgot", form_data={"email": "known@example.com"})

    assert response.status_code == 302
    assert response.redirect_to == "/done"
    assert len(outbox) == 1
    assert outbox[0].to == ["known@example.com"]


def test_forgot_password_unknown_email_sends_nothing_without_leaking():
    client = Client()

    response = client.post("/forgot", form_data={"email": "ghost@example.com"})

    # Identical 302 -> /done as the known-email case: no existence leak.
    assert response.status_code == 302
    assert response.redirect_to == "/done"
    assert len(outbox) == 0


# Reset password
def test_reset_password_valid_token_sets_new_password():
    make_user(email="reset@example.com", password=OLD_PASSWORD)

    # Request the reset email and follow the tokened link it carries.
    client = Client()
    client.post("/forgot", form_data={"email": "reset@example.com"})
    assert len(outbox) == 1
    match = re.search(r"/reset\?token=[^\s\"'<>]+", outbox[0].body)
    assert match, "reset email should contain a tokened /reset link"
    assert client.get(match.group(0), follow_redirects=True).status_code == 200

    response = client.post(
        "/reset",
        form_data={"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD},
    )

    assert response.status_code == 302
    assert password_works("reset@example.com", NEW_PASSWORD)
    assert not password_works("reset@example.com", OLD_PASSWORD)


def test_reset_password_invalid_token_is_rejected():
    client = Client()

    response = client.get("/reset?token=not-a-real-token", follow_redirects=True)

    assert response.status_code == 400
    assert not is_logged_in(client)


# Change password
def test_change_password_correct_old_password_changes_it():
    client = Client()
    login_client(client, make_user(email="change-ok@example.com"))

    response = client.post(
        "/change",
        form_data={
            "current_password": OLD_PASSWORD,
            "new_password1": NEW_PASSWORD,
            "new_password2": NEW_PASSWORD,
        },
    )

    assert response.status_code == 302
    assert password_works("change-ok@example.com", NEW_PASSWORD)
    assert not password_works("change-ok@example.com", OLD_PASSWORD)


def test_change_password_without_a_session_hash():
    """An empty setting keeps other sessions logged in after a password change."""
    client = Client()
    login_client(client, make_user(email="no-hash@example.com"))

    with override_settings(AUTH_USER_SESSION_HASH_FIELD=""):
        response = client.post(
            "/change",
            form_data={
                "current_password": OLD_PASSWORD,
                "new_password1": NEW_PASSWORD,
                "new_password2": NEW_PASSWORD,
            },
        )
        assert is_logged_in(client)

    assert response.status_code == 302
    assert password_works("no-hash@example.com", NEW_PASSWORD)


def test_change_password_wrong_old_password_is_rejected():
    client = Client()
    login_client(client, make_user(email="change-bad@example.com"))

    response = client.post(
        "/change",
        form_data={
            "current_password": WRONG_PASSWORD,
            "new_password1": NEW_PASSWORD,
            "new_password2": NEW_PASSWORD,
        },
    )

    assert response.status_code == 200
    assert "form-error" in response.text
    assert password_works("change-bad@example.com", OLD_PASSWORD)  # unchanged


def test_change_password_mismatched_new_passwords_are_rejected():
    client = Client()
    login_client(client, make_user(email="change-mismatch@example.com"))

    response = client.post(
        "/change",
        form_data={
            "current_password": OLD_PASSWORD,
            "new_password1": NEW_PASSWORD,
            "new_password2": WRONG_PASSWORD,
        },
    )

    assert response.status_code == 200
    assert "form-error" in response.text
    assert password_works("change-mismatch@example.com", OLD_PASSWORD)  # unchanged
