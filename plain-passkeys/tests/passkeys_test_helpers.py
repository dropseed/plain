import json
from typing import Any

from app.users.models import User
from plain.auth.testing import login_client
from plain.passkeys.models import Passkey
from plain.passkeys.testing import SoftwarePasskey
from plain.testing import Client

LINK_EXPIRED = "This link doesn&#39;t work anymore"
NOT_VERIFIED = "couldn&#39;t be verified"
TOO_LONG = "That took too long"


def begin(client: Client, path: str) -> dict[str, Any]:
    response = client.post(path, form_data={"passkey_step": "begin"})
    assert response.status_code == 200
    return response.json_data


def complete(client: Client, path: str, credential: dict[str, Any], **form_data: str):
    return client.post(
        path, form_data={"credential": json.dumps(credential), **form_data}
    )


def register(client: Client, path: str = "/register-first", **attributes: Any):
    """Register a new software passkey with a signed-in client."""
    software_passkey = SoftwarePasskey(**attributes)
    credential = software_passkey.register(begin(client, path))
    response = complete(client, path, credential)
    assert response.status_code == 302, response.text
    return software_passkey


def login(client: Client, software_passkey: SoftwarePasskey, path: str = "/login"):
    return complete(client, path, software_passkey.authenticate(begin(client, path)))


def create_user_with_passkey(
    email: str = "user@example.com", **attributes: Any
) -> tuple[User, SoftwarePasskey]:
    user = User.query.create(email=email)
    client = Client()
    login_client(client, user)
    return user, register(client, **attributes)


def create_unconfirmed_client() -> tuple[Client, User, SoftwarePasskey]:
    """A client signed in without a passkey, for a user who has one."""
    user, software_passkey = create_user_with_passkey()
    client = Client()
    login_client(client, user)
    return client, user, software_passkey


def get_passkeys(user: User) -> list[Passkey]:
    return list(Passkey.query.where(Passkey.user.id.equals(user.id)))


def is_logged_in(client: Client) -> bool:
    return client.get("/").status_code == 200


def is_redirect(response: Any, path: str) -> bool:
    """Whether the response redirects to the path, with any query string."""
    return (response.redirect_to or "").partition("?")[0] == path
