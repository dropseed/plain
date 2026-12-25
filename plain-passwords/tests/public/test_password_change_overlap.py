"""Changing a password while another request uses the same session."""

from concurrent.futures import ThreadPoolExecutor

from app.users.models import User
from plain.auth.testing import login_client
from plain.passwords import views
from plain.postgres.db import return_database_connection
from plain.postgres.testing import isolated_db
from plain.testing import Client, patch


def get_whoami_status(session_key: str) -> int:
    """Request a page that needs a login, on a separate database connection."""
    client = Client()
    client.cookies["sessionid"] = session_key

    def run() -> int:
        try:
            return client.get("/whoami").status_code
        finally:
            return_database_connection()

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(run).result(timeout=30)


@isolated_db
def test_request_during_a_password_change_does_not_log_the_person_out():
    user = User.query.create(email="ada@example.com", password="sunflower-old-1")
    client = Client()
    login_client(client, user)
    old_key = client.cookies["sessionid"].value
    statuses = []
    update_session_auth_hash = views.update_session_auth_hash

    def request_then_update(*args):
        # The new password has been saved, and the session hasn't
        statuses.append(get_whoami_status(old_key))
        update_session_auth_hash(*args)

    with patch(views, "update_session_auth_hash", request_then_update):
        response = client.post(
            "/change",
            form_data={
                "current_password": "sunflower-old-1",
                "new_password1": "moonlight-new-2",
                "new_password2": "moonlight-new-2",
            },
        )

    assert response.status_code == 302
    assert statuses == [200]
    assert client.get("/whoami").status_code == 200
    assert get_whoami_status(old_key) != 200
