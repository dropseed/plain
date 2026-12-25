import re

from app.users.models import User
from passkeys_test_helpers import (
    LINK_EXPIRED,
    begin,
    complete,
    create_user_with_passkey,
    get_passkeys,
    is_logged_in,
    login,
    register,
)
from plain.email.testing import outbox
from plain.passkeys import views
from plain.passkeys.chores import ClearExpiredRecoveryLinks
from plain.passkeys.models import PasskeyRecoveryLink
from plain.passkeys.testing import SoftwarePasskey
from plain.passkeys.views import PasskeyRecoveryRequestView
from plain.testing import Client, patch


def request_link(email: str) -> str:
    outbox.clear()
    response = Client().post("/lost", form_data={"email": email})
    assert response.redirect_to == "/sent"
    (message,) = outbox
    match = re.search(r"https://testserver(/recovery\?token=[^\s\"<]+)", message.body)
    assert match
    return match[1]


def open_link(link: str) -> Client:
    client = Client()
    assert client.get(link).redirect_to == "/recovery"
    return client


def assert_link_is_dead(link: str) -> None:
    client = open_link(link)
    assert "recovery_user: None" in client.get("/recovery").text
    response = client.post("/recovery", form_data={"passkey_step": "begin"})
    assert response.status_code == 400
    assert "doesn't work anymore" in response.json_data["error"]


def test_recovery():
    user, _ = create_user_with_passkey()
    client = open_link(request_link("USER@example.com"))
    assert f"recovery_user: {user}" in client.get("/recovery").text
    assert not is_logged_in(client)

    new = register(client, "/recovery")

    assert is_logged_in(client)
    # Signed in with the new passkey, so the lost one can be deleted right away
    lost_passkey = get_passkeys(user)[0]
    assert client.post(f"/passkeys/{lost_passkey.id}/delete").status_code == 302
    other_client = Client()
    login(other_client, new)
    assert is_logged_in(other_client)


def test_recovery_while_signed_in_as_another_user():
    user, _ = create_user_with_passkey()
    _, other_passkey = create_user_with_passkey("other@example.com")
    client = Client()
    login(client, other_passkey)
    client.get(request_link("user@example.com"))

    new = register(client, "/recovery")

    assert is_logged_in(client)
    # Signed in as the recovered user, so this one is theirs to delete
    lost_passkey = get_passkeys(user)[0]
    assert client.post(f"/passkeys/{lost_passkey.id}/delete").status_code == 302
    other_client = Client()
    login(other_client, new)
    assert is_logged_in(other_client)


def test_recovery_sets_up_a_new_account():
    user = User.query.create(email="new@example.com")

    client = open_link(request_link("new@example.com"))
    register(client, "/recovery")

    assert is_logged_in(client)
    assert len(get_passkeys(user)) == 1


def test_unknown_email_gets_the_same_response():
    response = Client().post("/lost", form_data={"email": "nobody@example.com"})

    assert response.redirect_to == "/sent"
    assert len(outbox) == 0


def test_link_works_once():
    create_user_with_passkey()
    link = request_link("user@example.com")
    register(open_link(link), "/recovery")

    assert_link_is_dead(link)


def test_link_opened_in_two_places_works_once():
    user, _ = create_user_with_passkey()
    link = request_link("user@example.com")
    first, second = open_link(link), open_link(link)
    first_options, second_options = (
        begin(first, "/recovery"),
        begin(second, "/recovery"),
    )

    complete(first, "/recovery", SoftwarePasskey().register(first_options))
    response = complete(second, "/recovery", SoftwarePasskey().register(second_options))

    assert LINK_EXPIRED in response.text
    assert len(get_passkeys(user)) == 2
    assert not is_logged_in(second)


def test_link_stops_working_when_a_passkey_is_deleted():
    user, first = create_user_with_passkey()
    client = Client()
    login(client, first)
    register(client, "/register")
    link = request_link("user@example.com")

    client.post(f"/passkeys/{get_passkeys(user)[0].id}/delete")

    assert_link_is_dead(link)


def test_link_stops_working_when_the_email_changes():
    user, _ = create_user_with_passkey()
    link = request_link("user@example.com")
    user.email = "changed@example.com"
    user.update()

    assert_link_is_dead(link)


def test_link_expires():
    create_user_with_passkey()

    with patch(PasskeyRecoveryRequestView, "recovery_link_expires_in", -1):
        link = request_link("user@example.com")

    assert_link_is_dead(link)


def test_used_link_stays_dead_after_deleting_the_passkey_it_added():
    user, first = create_user_with_passkey()
    link = request_link("user@example.com")
    register(open_link(link), "/recovery")
    client = Client()
    login(client, first)

    client.post(f"/passkeys/{get_passkeys(user)[1].id}/delete")

    assert len(get_passkeys(user)) == 1
    assert_link_is_dead(link)


def test_link_is_not_created_for_another_host():
    create_user_with_passkey()
    outbox.clear()

    for email in ("user@example.com", "nobody@example.com"):
        for host in ("evil.example", "eviltestserver"):
            response = Client().post(f"https://{host}/lost", form_data={"email": email})
            assert response.status_code == 400
    assert len(outbox) == 0


def test_mail_failure_does_not_show_who_has_an_account():
    create_user_with_passkey()

    def fail(**kwargs):
        raise OSError("Mail server is down")

    with patch(views, "send_recovery_email", fail):
        response = Client().post("/lost", form_data={"email": "user@example.com"})

    assert response.redirect_to == "/sent"


def test_expired_links_are_deleted():
    create_user_with_passkey()
    request_link("user@example.com")
    with patch(PasskeyRecoveryRequestView, "recovery_link_expires_in", -1):
        request_link("user@example.com")

    ClearExpiredRecoveryLinks().run()

    assert PasskeyRecoveryLink.query.count() == 1


def test_changed_token():
    create_user_with_passkey()

    assert_link_is_dead(request_link("user@example.com")[:-2] + "xx")


def test_recovery_without_a_link():
    response = Client().post("/recovery", form_data={"passkey_step": "begin"})

    assert response.status_code == 400
