from app.users.models import User
from passkeys_test_helpers import (
    NOT_VERIFIED,
    TOO_LONG,
    begin,
    complete,
    create_unconfirmed_client,
    create_user_with_passkey,
    get_passkeys,
    is_logged_in,
    is_redirect,
    login,
    register,
)
from plain.auth.testing import login_client
from plain.email.testing import outbox
from plain.passkeys import ceremonies
from plain.passkeys.challenges import CHALLENGE_MAX_AGE
from plain.passkeys.testing import SoftwarePasskey
from plain.passkeys.views import PasskeyRegisterView
from plain.testing import Client, cases, patch


def create_logged_in_user() -> tuple[User, Client]:
    user = User.query.create(email="user@example.com")
    client = Client()
    login_client(client, user)
    return user, client


def test_register_first_passkey():
    user, client = create_logged_in_user()
    software_passkey = SoftwarePasskey()
    credential = software_passkey.register(begin(client, "/register-first"))

    response = complete(client, "/register-first", credential, name="Laptop")

    assert response.status_code == 302
    (passkey,) = get_passkeys(user)
    assert passkey.name == "Laptop"
    assert passkey.transports == ["internal", "hybrid"]
    assert passkey.is_backed_up is True

    other_client = Client()
    login(other_client, software_passkey)
    assert is_logged_in(other_client)


def test_register_sends_an_email():
    user, client = create_logged_in_user()

    register(client)

    (email,) = outbox
    assert email.to == [user.email]
    assert email.subject == "A passkey was added to your account"


def test_register_options():
    _, client = create_logged_in_user()

    options = begin(client, "/register-first")

    assert options["rp"]["id"] == "testserver"
    assert options["user"]["name"] == "user@example.com"
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    # The browser gives up before the challenge expires
    assert 0 < options["timeout"] < CHALLENGE_MAX_AGE * 1000


def test_register_requires_login():
    client = Client()

    assert is_redirect(client.get("/register"), "/login")
    assert is_redirect(client.post("/register", form_data={}), "/login")


def test_first_passkey_is_refused_by_default():
    _, client = create_logged_in_user()

    assert client.get("/register").status_code == 403
    response = client.post("/register", form_data={"passkey_step": "begin"})
    assert response.status_code == 403


@cases("/register", "/register-first")
def test_second_passkey_needs_confirmation(path):
    """Being signed in some other way isn't enough once there's a passkey."""
    client, user, _ = create_unconfirmed_client()

    response = client.post(path, form_data={"passkey_step": "begin"})

    assert is_redirect(response, "/confirm")
    assert len(get_passkeys(user)) == 1


def test_completing_without_starting_is_refused():
    """The final post isn't checked for a confirmation, so it needs a challenge."""
    client, user, _ = create_unconfirmed_client()
    options = begin(client, "/confirm")
    options |= {"rp": {"id": "testserver"}, "user": {"id": "dXNlcg"}}

    response = complete(client, "/register", SoftwarePasskey().register(options))

    assert TOO_LONG in response.text
    assert len(get_passkeys(user)) == 1


def test_confirmation_can_expire_while_the_browser_creates_a_passkey():
    user, first = create_user_with_passkey()
    client = Client()
    login(client, first)
    credential = SoftwarePasskey().register(begin(client, "/register"))

    with patch(PasskeyRegisterView, "passkey_confirm_max_age", -1):
        assert is_redirect(client.get("/register"), "/confirm")
        response = complete(client, "/register", credential)

    assert response.redirect_to == "/"
    assert len(get_passkeys(user)) == 2


def test_second_passkey():
    user, first = create_user_with_passkey()
    client = Client()
    login(client, first)

    options = begin(client, "/register")
    second = SoftwarePasskey()
    response = complete(client, "/register", second.register(options))

    assert response.status_code == 302
    # The browser uses this to refuse a device that already has a passkey
    assert len(options["excludeCredentials"]) == 1
    assert first.user_handle == second.user_handle
    assert len(get_passkeys(user)) == 2


def test_credential_id_cannot_be_registered_twice():
    _, software_passkey = create_user_with_passkey()
    other = User.query.create(email="other@example.com")
    client = Client()
    login_client(client, other)

    credential = software_passkey.register(begin(client, "/register-first"))
    response = complete(client, "/register-first", credential)

    assert "couldn&#39;t be added" in response.text
    assert get_passkeys(other) == []


def test_name_is_checked_before_the_browser_creates_a_passkey():
    _, client = create_logged_in_user()

    response = client.post(
        "/register-first", form_data={"passkey_step": "begin", "name": "x" * 101}
    )

    assert response.status_code == 400
    assert "at most 100 characters" in response.json_data["error"]


def test_challenge_for_another_user():
    """Signing in as someone else between the two requests doesn't mix them up."""
    _, client = create_logged_in_user()
    credential = SoftwarePasskey().register(begin(client, "/register-first"))
    other = User.query.create(email="other@example.com")
    login_client(client, other)

    response = complete(client, "/register-first", credential)

    assert response.status_code == 200
    assert get_passkeys(other) == []


@cases(
    ("origin", "https://evil.example"),
    ("is_cross_origin", True),
    ("is_user_verified", False),
    ("is_backup_eligible", False),
)
def test_refused(attribute, value):
    user, client = create_logged_in_user()
    software_passkey = SoftwarePasskey(**{attribute: value})

    credential = software_passkey.register(begin(client, "/register-first"))
    response = complete(client, "/register-first", credential)

    assert NOT_VERIFIED in response.text
    assert get_passkeys(user) == []


def test_mail_failure_does_not_undo_registration():
    user, client = create_logged_in_user()

    def fail(**kwargs):
        raise OSError("Mail server is down")

    with patch(ceremonies, "send_passkey_added_email", fail):
        register(client)

    assert len(get_passkeys(user)) == 1
