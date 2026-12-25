import json

from passkeys_test_helpers import (
    NOT_VERIFIED,
    TOO_LONG,
    begin,
    complete,
    create_user_with_passkey,
    get_passkeys,
    is_logged_in,
    login,
)
from plain.auth.requests import get_request_user
from plain.passkeys import challenges
from plain.passkeys.testing import SoftwarePasskey
from plain.testing import Client, cases, override_settings, patch


def assert_refused(client: Client, response, message: str = NOT_VERIFIED) -> None:
    assert response.status_code == 200
    assert message in response.text
    assert not is_logged_in(client)


def test_login():
    user, software_passkey = create_user_with_passkey()
    client = Client()

    response = login(client, software_passkey)

    assert response.status_code == 302
    assert response.redirect_to == "/"
    home = client.get("/")
    assert home.status_code == 200
    assert get_request_user(home.request) == user


def test_login_updates_the_passkey():
    user, software_passkey = create_user_with_passkey(sign_count=1)
    before = get_passkeys(user)[0]
    software_passkey.sign_count = 5
    software_passkey.is_backed_up = False

    login(Client(), software_passkey)

    after = get_passkeys(user)[0]
    assert after.sign_count == 5
    assert after.is_backed_up is False
    assert after.last_used_at > before.last_used_at


def test_login_options_do_not_name_any_passkeys():
    create_user_with_passkey()

    options = begin(Client(), "/login")

    assert not options.get("allowCredentials")
    assert options["userVerification"] == "required"
    assert options["rpId"] == "testserver"


def test_login_redirects_to_next():
    _, software_passkey = create_user_with_passkey()

    response = login(Client(), software_passkey, path="/login?next=/secret")

    assert response.redirect_to == "/secret"


@cases("https://evil.example/", "//evil.example/")
def test_login_ignores_an_external_next(next_url):
    _, software_passkey = create_user_with_passkey()

    response = login(Client(), software_passkey, path=f"/login?next={next_url}")

    assert response.redirect_to == "/"


def test_logged_in_user_is_redirected():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)

    assert client.get("/login").status_code == 302


def test_credential_cannot_be_used_twice():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    credential = software_passkey.authenticate(begin(client, "/login"))
    assert complete(client, "/login", credential).status_code == 302

    # In the same session, since logging out would remove the challenge anyway
    assert TOO_LONG in complete(client, "/login", credential).text


def test_failed_attempt_uses_up_the_challenge():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    options = begin(client, "/login")
    software_passkey.is_user_verified = False
    assert_refused(
        client, complete(client, "/login", software_passkey.authenticate(options))
    )
    software_passkey.is_user_verified = True

    response = complete(client, "/login", software_passkey.authenticate(options))

    assert_refused(client, response, TOO_LONG)


def test_challenge_expires():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    with patch(challenges, "CHALLENGE_MAX_AGE", -1):
        options = begin(client, "/login")

    response = complete(client, "/login", software_passkey.authenticate(options))

    assert_refused(client, response, TOO_LONG)


def test_challenge_from_another_session():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    begin(client, "/login")
    credential = software_passkey.authenticate(begin(Client(), "/login"))

    assert_refused(client, complete(client, "/login", credential))


@cases(
    ("origin", "https://evil.example"),
    ("origin", "https://sub.testserver"),
    ("origin", "https://testserver:8443"),
    ("origin", "http://testserver"),
    ("is_cross_origin", True),
    ("is_user_verified", False),
    # Backed up, but not eligible for backup
    ("is_backup_eligible", False),
    ("user_handle", None),
    ("user_handle", b"someone else"),
)
def test_refused(attribute, value):
    _, software_passkey = create_user_with_passkey()
    setattr(software_passkey, attribute, value)
    client = Client()

    assert_refused(client, login(client, software_passkey))


def test_wrong_key():
    _, software_passkey = create_user_with_passkey()
    software_passkey.private_key = SoftwarePasskey().private_key
    client = Client()

    assert_refused(client, login(client, software_passkey))


def test_wrong_rp_id():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    options = {**begin(client, "/login"), "rpId": "evil.example"}

    assert_refused(
        client, complete(client, "/login", software_passkey.authenticate(options))
    )


def test_changing_the_rp_id_setting_refuses_existing_passkeys():
    _, software_passkey = create_user_with_passkey()
    client = Client()

    with override_settings(PASSKEYS_RP_ID="other.example"):
        assert_refused(client, login(client, software_passkey))


def test_unknown_passkey():
    client = Client()

    assert_refused(
        client, login(client, SoftwarePasskey()), "isn&#39;t registered here"
    )


@cases((0, True), (6, True), (5, False), (4, False))
def test_sign_count(sign_count, is_accepted):
    """A count that doesn't go up is refused, unless the passkey doesn't count."""
    _, software_passkey = create_user_with_passkey(
        sign_count=0 if sign_count == 0 else 5
    )
    software_passkey.sign_count = sign_count
    client = Client()

    login(client, software_passkey)

    assert is_logged_in(client) is is_accepted


@cases(
    "",
    "not json",
    "null",
    "1",
    '"text"',
    "[]",
    "{}",
    '{"id": 1, "rawId": 1, "type": "public-key", "response": {}}',
    '{"id": "AA", "rawId": "AA", "type": "public-key", "response": null}',
    json.dumps(
        {
            "id": "AA",
            "rawId": "AA",
            "type": "public-key",
            "response": {
                "clientDataJSON": "AA",
                "authenticatorData": "AA",
                "signature": "AA",
            },
        }
    ),
)
def test_malformed_credential(credential):
    client = Client()
    begin(client, "/login")

    response = client.post("/login", form_data={"credential": credential})

    assert response.status_code == 200
    assert "Please try again" in response.text


@cases({"credential": ""}, {})
def test_form_submitted_without_the_script(form_data):
    response = Client().post("/login", form_data=form_data)

    assert response.status_code == 200
    # The template only shows errors that aren't about a field
    assert response.text.count("didn&#39;t provide a passkey") == 1
