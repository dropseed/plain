from passkeys_test_helpers import (
    NOT_VERIFIED,
    begin,
    complete,
    create_unconfirmed_client,
    create_user_with_passkey,
    is_redirect,
    login,
)
from plain.auth.testing import login_client
from plain.passkeys import sessions, views
from plain.passkeys.views import PasskeyConfirmedView
from plain.testing import Client, cases, patch


def test_login_counts_as_confirmation():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)

    assert client.get("/secret").text == "secret"


def test_confirm():
    client, _, software_passkey = create_unconfirmed_client()
    response = client.get("/secret?a=1&b=2")
    assert response.redirect_to == "/confirm?next=/secret%3Fa%3D1%26b%3D2"

    options = begin(client, "/confirm")
    credential = software_passkey.authenticate(options)
    response = complete(client, response.redirect_to, credential)

    assert response.redirect_to == "/secret?a=1&b=2"
    assert client.get("/secret").text == "secret"
    (allowed,) = options["allowCredentials"]
    assert allowed["transports"] == ["internal", "hybrid"]


def test_confirmation_expires():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)

    with patch(PasskeyConfirmedView, "passkey_confirm_max_age", -1):
        assert is_redirect(client.get("/secret"), "/confirm")


def test_post_goes_back_to_the_page_with_the_form():
    client, _, _ = create_unconfirmed_client()

    response = client.post(
        "/secret", headers={"Referer": "https://testserver/settings?tab=1"}
    )
    assert response.redirect_to == "/confirm?next=/settings%3Ftab%3D1"

    response = client.post("/secret", headers={"Referer": "https://evil.example/x"})
    assert response.redirect_to == "/confirm?next=/"


def test_another_users_passkey():
    client, _, _ = create_unconfirmed_client()
    _, other_passkey = create_user_with_passkey("other@example.com")

    credential = other_passkey.authenticate(begin(client, "/confirm"))
    response = complete(client, "/confirm", credential)

    assert NOT_VERIFIED in response.text
    assert client.get("/secret").status_code == 302


def test_login_challenge_cannot_be_used_to_confirm():
    client, _, software_passkey = create_unconfirmed_client()

    credential = software_passkey.authenticate(begin(client, "/login"))
    complete(client, "/confirm", credential)

    assert client.get("/secret").status_code == 302


def test_confirm_requires_login():
    assert is_redirect(Client().get("/confirm"), "/login")


def test_confirmation_does_not_carry_over_to_another_user():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)
    other, _ = create_user_with_passkey("other@example.com")

    login_client(client, other)

    assert is_redirect(client.get("/secret"), "/confirm")


def test_confirmation_only_counts_for_the_user_who_confirmed():
    _, software_passkey = create_user_with_passkey()
    other, _ = create_user_with_passkey("other@example.com")
    client = Client()
    login(client, software_passkey)
    assert client.get("/secret").status_code == 200

    # The session stays the same, unlike when another user logs in
    with patch(sessions, "get_request_user", lambda request: other):
        assert is_redirect(client.get("/secret"), "/confirm")


@cases("/secret", "/confirm", "/register", "/register-first")
def test_refused_while_impersonating(path):
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)
    assert client.get(path).status_code == 200

    with patch(views, "get_request_impersonator", lambda request: object()):
        assert client.get(path).status_code == 403
