from app.users.models import User
from passkeys_test_helpers import (
    create_unconfirmed_client,
    create_user_with_passkey,
    get_passkeys,
    is_logged_in,
    is_redirect,
    login,
    register,
)
from plain.passkeys.models import Passkey, PasskeyRecoveryLink
from plain.passkeys.views import PasskeyDeleteView
from plain.sessions.testing import get_client_session
from plain.testing import Client, patch
from plain.utils import timezone


def test_delete_ends_its_sessions():
    user, lost = create_user_with_passkey()
    lost_client = Client()
    login(lost_client, lost)
    client = Client()
    login(client, lost)
    kept = register(client, "/register")
    client = Client()
    login(client, kept)
    lost_passkey, kept_passkey = get_passkeys(user)

    response = client.post(f"/passkeys/{lost_passkey.id}/delete")

    assert response.status_code == 302
    assert get_passkeys(user) == [kept_passkey]
    assert is_logged_in(client)
    assert not is_logged_in(lost_client)
    assert "isn&#39;t registered here" in login(Client(), lost).text


def test_delete_ends_a_session_that_used_another_passkey_later():
    user, stolen = create_user_with_passkey()
    stolen_client = Client()
    login(stolen_client, stolen)
    kept = register(stolen_client, "/register")
    client = Client()
    login(client, kept)

    client.post(f"/passkeys/{get_passkeys(user)[0].id}/delete")

    assert is_logged_in(client)
    assert not is_logged_in(stolen_client)


def test_delete_ends_a_session_whose_key_changed_since():
    user, stolen = create_user_with_passkey()
    client = Client()
    login(client, stolen)
    # Changing a password does this
    session = get_client_session(client)
    session.cycle_key()
    assert session.session_key
    client.cookies["sessionid"] = session.session_key
    assert is_logged_in(client)

    get_passkeys(user)[0].delete()

    assert not is_logged_in(client)


def test_deleting_with_a_queryset_ends_the_same_things():
    user, software_passkey = create_user_with_passkey()
    other_user, other_passkey = create_user_with_passkey("other@example.com")
    client, other_client = Client(), Client()
    login(client, software_passkey)
    login(other_client, other_passkey)
    for passkey_user in (user, other_user):
        PasskeyRecoveryLink.query.create(
            user=passkey_user, email=passkey_user.email, expires_at=timezone.now()
        )

    assert Passkey.query.where(Passkey.user.id.equals(user.id)).delete() == 1

    assert not is_logged_in(client)
    assert is_logged_in(other_client)
    assert PasskeyRecoveryLink.query.get().user == other_user


def test_deleting_this_sessions_passkey_logs_out():
    user, first = create_user_with_passkey()
    client = Client()
    login(client, first)
    register(client, "/register")

    client.post(f"/passkeys/{get_passkeys(user)[0].id}/delete")

    assert not is_logged_in(client)


def test_cannot_delete_the_only_passkey():
    user, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)
    path = f"/passkeys/{get_passkeys(user)[0].id}/delete"

    assert client.post(path).status_code == 400
    assert len(get_passkeys(user)) == 1

    with patch(PasskeyDeleteView, "can_delete_last_passkey", True):
        assert client.post(path).status_code == 302
    assert get_passkeys(user) == []


def test_cannot_delete_another_users_passkey():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    login(client, software_passkey)
    other, _ = create_user_with_passkey("other@example.com")

    response = client.post(f"/passkeys/{get_passkeys(other)[0].id}/delete")

    assert response.status_code == 404
    assert len(get_passkeys(other)) == 1


def test_delete_needs_confirmation():
    client, user, _ = create_unconfirmed_client()

    response = client.post(f"/passkeys/{get_passkeys(user)[0].id}/delete")

    assert is_redirect(response, "/confirm")
    assert len(get_passkeys(user)) == 1


def test_deleting_a_user_deletes_their_passkeys():
    user, software_passkey = create_user_with_passkey()

    User.query.get(user.id).delete()

    assert "isn&#39;t registered here" in login(Client(), software_passkey).text
