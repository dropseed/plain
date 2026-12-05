"""Shared test helpers.

A uniquely-named module so type-checking resolves it
unambiguously across the workspace's shared test path.
"""

import base64
import hashlib
import html
import re
import secrets
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from plain.auth.testing import login_client
from plain.testing import Client, ClientResponse
from plain.utils import timezone

# The resource tokens are issued for, unless a test says otherwise.
RESOURCE = "https://mcp.example.com/mcp"

# Registered on the app make_public_app() creates.
REDIRECT_URI = "http://localhost:3000/callback"


def make_user(*, email: str = "test@example.com") -> Any:
    from app.users.models import User

    return User.query.create(email=email)


def make_public_app() -> Any:
    """A public client (no secret) — how Claude registers via DCR."""
    from plain.oauthserver.models import OAuthApplication

    return OAuthApplication.query.create(
        name="Test App",
        redirect_uris=(
            "https://claude.ai/api/mcp/auth_callback http://localhost:3000/callback"
        ),
    )


def login_as(user: Any) -> Client:
    client = Client()
    login_client(client, user)
    return client


def generate_pkce_pair() -> tuple[str, str]:
    """Return a (code_verifier, code_challenge) S256 pair."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def make_auth_code(
    application: Any,
    user: Any,
    code_challenge: str,
    *,
    redirect_uri: str = REDIRECT_URI,
    scope: str = "read",
    resource: str = RESOURCE,
) -> Any:
    """Persist an unexpired authorization code, as an approved consent would."""
    from plain.oauthserver.models import AuthorizationCode

    return AuthorizationCode.query.create(
        application=application,
        user=user,
        redirect_uri=redirect_uri,
        scope=scope,
        resource=resource,
        code_challenge=code_challenge,
        expires_at=timezone.now() + timedelta(minutes=10),
    )


def issue_token_pair(
    application: Any,
    user: Any,
    *,
    access: str = "access-value",
    refresh: str = "refresh-value",
    scope: str = "read",
    resource: str = RESOURCE,
) -> tuple[Any, Any]:
    """Persist a paired access + refresh token with known plaintext values."""
    from plain.oauthserver.models import AccessToken, RefreshToken, _hash_token

    now = timezone.now()
    access_token = AccessToken.query.create(
        application=application,
        user=user,
        scope=scope,
        resource=resource,
        token_hash=_hash_token(access),
        expires_at=now + timedelta(hours=1),
    )
    refresh_token = RefreshToken.query.create(
        application=application,
        user=user,
        access_token=access_token,
        token_hash=_hash_token(refresh),
        expires_at=now + timedelta(days=30),
    )
    return access_token, refresh_token


def authorization_response_location(response: ClientResponse) -> str:
    """The client URL that a POST to /oauth/authorize sends the browser to.

    The endpoint responds with an HTML page that navigates to the client, not
    a 302, so the URL is read from the page's link.
    """
    match = re.search(r'<a href="([^"]*)"', response.text)
    assert match is not None, "The response is not the redirect page"
    return html.unescape(match.group(1))


def authorization_response_params(response: ClientResponse) -> dict[str, str]:
    """The query parameters of `authorization_response_location`."""
    location = authorization_response_location(response)
    return dict(parse_qsl(urlsplit(location).query))


def meta_refresh_location(response: ClientResponse) -> str:
    """The URL the redirect page's `<meta http-equiv="refresh">` navigates to.

    Follows the HTML rule for the `content` attribute: a quoted URL ends at
    the next occurrence of the opening quote character, and an unquoted one
    runs to the end.
    """
    match = re.search(r'<meta http-equiv="refresh" content="([^"]*)"', response.text)
    assert match is not None, "The response has no meta refresh"
    content = html.unescape(match.group(1))
    delay, _, url = content.partition("url=")
    assert delay.strip() == "0;"
    quote = url[:1]
    if quote in ("'", '"'):
        return url[1:].split(quote, 1)[0]
    return url
