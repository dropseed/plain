"""Requests that overlap, each on its own database connection."""

import threading

from passkeys_test_helpers import (
    begin,
    complete,
    create_unconfirmed_client,
    create_user_with_passkey,
    get_passkeys,
    is_logged_in,
    login,
    register,
)
from plain.passkeys import ceremonies, recovery, views
from plain.passkeys.testing import SoftwarePasskey
from plain.postgres.db import return_database_connection
from plain.postgres.testing import isolated_db
from plain.testing import Client, build_request, patch


def start_thread(action) -> threading.Thread:
    def run():
        try:
            action()
        finally:
            return_database_connection()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def wait_for(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(30)
        assert not thread.is_alive()


def run_together(*actions) -> None:
    wait_for([start_thread(action) for action in actions])


def copy_client(client: Client) -> Client:
    copy = Client()
    copy.cookies["sessionid"] = client.cookies["sessionid"].value
    return copy


@isolated_db
def test_credential_sent_twice_at_once_logs_in_once():
    _, software_passkey = create_user_with_passkey()
    client = Client()
    credential = software_passkey.authenticate(begin(client, "/login"))
    clients = [copy_client(client), copy_client(client)]
    both_loaded_the_session = threading.Barrier(2)
    complete_login = views.complete_login

    def wait_then_complete(*args, **kwargs):
        both_loaded_the_session.wait(10)
        return complete_login(*args, **kwargs)

    with patch(views, "complete_login", wait_then_complete):
        run_together(
            lambda: complete(clients[0], "/login", credential),
            lambda: complete(clients[1], "/login", credential),
        )

    assert sorted(is_logged_in(c) for c in clients) == [False, True]


def delete_passkey_during(target: str, client: Client, path: str, user, credential):
    """Delete the user's passkey in another request, when `path` reaches `target`."""
    original = getattr(ceremonies, target)
    threads = []

    def delete_then_continue(*args, **kwargs):
        thread = start_thread(lambda: get_passkeys(user)[0].delete())
        # Either it finishes here, or it waits for this request
        thread.join(0.5)
        threads.append(thread)
        return original(*args, **kwargs)

    with patch(ceremonies, target, delete_then_continue):
        complete(client, path, credential)
    wait_for(threads)
    assert get_passkeys(user) == []


@isolated_db
def test_passkey_deleted_during_login_ends_the_new_session():
    user, software_passkey = create_user_with_passkey()
    client = Client()
    credential = software_passkey.authenticate(begin(client, "/login"))

    delete_passkey_during("login", client, "/login", user, credential)

    assert not is_logged_in(client)


@isolated_db
def test_passkey_deleted_during_confirm_ends_the_session():
    client, user, software_passkey = create_unconfirmed_client()
    credential = software_passkey.authenticate(begin(client, "/confirm"))

    delete_passkey_during("record_passkey_use", client, "/confirm", user, credential)

    assert not is_logged_in(client)


@isolated_db
def test_recovery_link_used_twice_at_once_works_once():
    user, _ = create_user_with_passkey()
    url = recovery.get_recovery_url(
        build_request("GET", "/"), user, "passkey_recovery", expires_in=60
    )
    clients = [Client(), Client()]
    credentials = []
    for client in clients:
        client.get(url)
        credentials.append(SoftwarePasskey().register(begin(client, "/recovery")))
    use_recovery_link = ceremonies.use_recovery_link
    both_verified = threading.Barrier(2)

    def wait_then_use(*args, **kwargs):
        both_verified.wait(10)
        return use_recovery_link(*args, **kwargs)

    with patch(ceremonies, "use_recovery_link", wait_then_use):
        run_together(
            lambda: complete(clients[0], "/recovery", credentials[0]),
            lambda: complete(clients[1], "/recovery", credentials[1]),
        )

    assert sorted(is_logged_in(c) for c in clients) == [False, True]
    assert len(get_passkeys(user)) == 2


@isolated_db
def test_deleting_the_last_two_passkeys_at_once_keeps_one():
    user, first_passkey = create_user_with_passkey()
    clients = [Client(), Client()]
    login(clients[0], first_passkey)
    second_passkey = register(clients[0], "/register")
    login(clients[1], second_passkey)
    first, second = get_passkeys(user)
    both_allowed = threading.Barrier(2)
    check_auth = views.PasskeyDeleteView.check_auth

    def check_auth_then_wait(self):
        check_auth(self)
        both_allowed.wait(10)

    with patch(views.PasskeyDeleteView, "check_auth", check_auth_then_wait):
        run_together(
            lambda: clients[0].post(f"/passkeys/{first.id}/delete"),
            lambda: clients[1].post(f"/passkeys/{second.id}/delete"),
        )

    assert len(get_passkeys(user)) == 1
