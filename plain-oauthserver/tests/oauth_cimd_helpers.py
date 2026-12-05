"""Shared fixtures for the Client ID Metadata Document tests.

The documents are frozen copies of what each client really serves, so the
tests show which real clients this server accepts.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from oauth_helpers import RESOURCE
from plain.oauthserver import cimd
from plain.oauthserver.cimd import ClientMetadataError
from plain.testing import patch

# Frozen from the live documents on 2026-09-03.
CLAUDE_URL = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
CLAUDE_DOCUMENT: dict[str, Any] = {
    "client_id": CLAUDE_URL,
    "client_name": "Claude",
    "client_uri": "https://claude.ai",
    "redirect_uris": [CLAUDE_REDIRECT],
    "grant_types": [
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
    ],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}

# Claude Code listens on a random loopback port, so its redirect URIs have none.
CLAUDE_CODE_URL = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE_DOCUMENT: dict[str, Any] = {
    "client_id": CLAUDE_CODE_URL,
    "client_name": "Claude Code",
    "client_uri": "https://claude.ai",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}

# ChatGPT prefers private_key_jwt but also offers "none", which is what this
# server uses.
CHATGPT_URL = "https://chatgpt.com/oauth/client.json"
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CHATGPT_DOCUMENT: dict[str, Any] = {
    "client_id": CHATGPT_URL,
    "client_name": "ChatGPT",
    "redirect_uris": [CHATGPT_REDIRECT],
    "token_endpoint_auth_method": "private_key_jwt",
    "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
    "grant_types": [
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:jwt-bearer",
    ],
    "response_types": ["code"],
}

VSCODE_URL = "https://vscode.dev/oauth/client-metadata.json"
VSCODE_DOCUMENT: dict[str, Any] = {
    "client_id": VSCODE_URL,
    "client_name": "Visual Studio Code",
    "redirect_uris": ["http://127.0.0.1:33418/", "https://vscode.dev/redirect"],
    "grant_types": [
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:device_code",
    ],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
    "application_type": "native",
}

REAL_DOCUMENTS: dict[str, dict[str, Any]] = {
    CLAUDE_URL: CLAUDE_DOCUMENT,
    CLAUDE_CODE_URL: CLAUDE_CODE_DOCUMENT,
    CHATGPT_URL: CHATGPT_DOCUMENT,
    VSCODE_URL: VSCODE_DOCUMENT,
}


class FakeFetch:
    """Replaces the network fetch: serves documents by URL and records each call.

    A URL with no document fails like a 404. Set `failure` to make every call
    raise that error instead.
    """

    def __init__(self, documents: dict[str, dict[str, Any]], *, ttl: int = 3600):
        self.documents = dict(documents)
        self.ttl = ttl
        self.calls: list[str] = []
        self.failure: ClientMetadataError | None = None

    def __call__(self, url: str) -> tuple[dict[str, Any], int]:
        self.calls.append(url)
        if self.failure is not None:
            raise self.failure
        if url not in self.documents:
            raise ClientMetadataError(
                "The client's metadata document responded with status 404"
            )
        return self.documents[url], self.ttl


@contextmanager
def fake_metadata_fetch(
    documents: dict[str, dict[str, Any]] | None = None,
) -> Generator[FakeFetch]:
    """Serve `documents` (the real clients' by default) in place of the network."""
    fake = FakeFetch(REAL_DOCUMENTS if documents is None else documents)
    with patch(cimd, "fetch_metadata_document", fake):
        yield fake


def authorize_params(
    client_id: str, redirect_uri: str, code_challenge: str, **extra: str
) -> dict[str, str]:
    """The parameters of an authorization request, for GET or POST."""
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "offline_access",
        "state": "s",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
        **extra,
    }
