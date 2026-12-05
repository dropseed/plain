"""Unit tests for the pieces below the HTTP contract."""

from app.users.models import User
from oauth_helpers import generate_pkce_pair
from plain.oauthserver.models import (
    AuthorizationCode,
    OAuthApplication,
    _clean_client_name,
    _hash_token,
    _is_allowed_redirect_uri,
)
from plain.oauthserver.views import _with_query
from plain.testing import case, cases
from plain.utils import timezone


def unsaved_code(*, code_challenge: str) -> AuthorizationCode:
    """An in-memory AuthorizationCode for exercising its pure methods.

    The typed constructor requires every non-defaulted field, so the relation
    and expiry values are filler — `verify_code_challenge` reads none of them.
    """
    return AuthorizationCode(
        application=OAuthApplication(redirect_uris="https://app.example.com/cb"),
        user=User(email="pkce@example.com"),
        redirect_uri="https://app.example.com/cb",
        expires_at=timezone.now(),
        code_challenge=code_challenge,
    )


# PKCE
def test_pkce_s256_match():
    verifier, challenge = generate_pkce_pair()
    code = unsaved_code(code_challenge=challenge)
    assert code.verify_code_challenge(verifier) is True


def test_pkce_s256_mismatch():
    _, challenge = generate_pkce_pair()
    code = unsaved_code(code_challenge=challenge)
    assert code.verify_code_challenge("wrong") is False


def test_pkce_non_s256_challenge_rejected():
    # Verification is always S256, so a plain-style challenge (the challenge
    # equal to the verifier) can't match — PKCE downgrade is impossible.
    code = unsaved_code(code_challenge="abc")
    assert code.verify_code_challenge("abc") is False


# Redirect matching
def test_redirect_exact_match():
    app = OAuthApplication(redirect_uris="https://app.example.com/cb")
    assert app.is_valid_redirect_uri("https://app.example.com/cb")
    assert not app.is_valid_redirect_uri("https://app.example.com/other")


def test_redirect_loopback_ignores_port():
    # RFC 8252: a CLI's loopback port is unknowable at registration time.
    app = OAuthApplication(redirect_uris="http://127.0.0.1/callback")
    assert app.is_valid_redirect_uri("http://127.0.0.1:53219/callback")
    assert app.is_valid_redirect_uri("http://127.0.0.1/callback")


def test_redirect_loopback_does_not_match_different_path():
    app = OAuthApplication(redirect_uris="http://localhost/callback")
    assert not app.is_valid_redirect_uri("http://localhost:5000/evil")


def test_redirect_loopback_matches_claude_code_portless_uris():
    # Claude Code's metadata document lists these two, without ports.
    app = OAuthApplication(
        redirect_uris="http://localhost/callback http://127.0.0.1/callback"
    )
    assert app.is_valid_redirect_uri("http://localhost:3118/callback")
    assert app.is_valid_redirect_uri("http://localhost:51234/callback")
    assert app.is_valid_redirect_uri("http://127.0.0.1:3000/callback")
    assert app.is_valid_redirect_uri("http://127.0.0.1:52000/callback")
    # IPv6 loopback isn't listed, and the two hosts aren't interchangeable.
    assert not app.is_valid_redirect_uri("http://[::1]:3118/callback")
    assert not app.is_valid_redirect_uri("http://localhost:3118/other")


def test_redirect_ipv6_loopback_ignores_port():
    app = OAuthApplication(redirect_uris="http://[::1]/callback")
    assert app.is_valid_redirect_uri("http://[::1]:53219/callback")
    assert app.is_valid_redirect_uri("http://[::1]/callback")
    assert not app.is_valid_redirect_uri("http://127.0.0.1:53219/callback")


def test_redirect_registered_loopback_port_is_also_ignored():
    app = OAuthApplication(redirect_uris="http://127.0.0.1:33418/")
    assert app.is_valid_redirect_uri("http://127.0.0.1:33418/")
    assert app.is_valid_redirect_uri("http://127.0.0.1:9/")


@cases(
    # urlparse puts everything before the "@" in userinfo and reports the
    # loopback host. A browser reads the backslash as a slash and goes to
    # evil.com.
    case("http://evil.com\\@127.0.0.1/callback", id="backslash before @"),
    case("http://evil.com\\@127.0.0.1:3000/callback", id="backslash and port"),
    case("http://user@127.0.0.1/callback", id="userinfo"),
    case("http://user:pw@127.0.0.1:3000/callback", id="userinfo with password"),
    case("http://127.0.0.1:3000/callback#fragment", id="fragment"),
    case("http://127.0.0.1:3000/callback?x=1", id="query"),
    case("http://127.0.0.1 :3000/callback", id="whitespace"),
    case("http://127.0.0.1.evil.com/callback", id="loopback as a prefix"),
    case("https://127.0.0.1:3000/callback", id="https"),
    case("http://[x]/cb", id="malformed bracketed host"),
    case("http://127.0.0.1]/callback", id="unmatched bracket"),
    case("http://\u2460\u2461\u2466.0.0.1/callback", id="non-ASCII digits"),
    case("https://claude.ai:443/api/mcp/auth_callback", id="default https port"),
    case("https://claude.ai/api/mcp/auth_callback?x=1", id="https with query"),
    case("https://CLAUDE.ai/api/mcp/auth_callback", id="https in another case"),
    case("", id="empty"),
)
def test_redirect_rejects_lookalikes(uri):
    app = OAuthApplication(
        redirect_uris="https://claude.ai/api/mcp/auth_callback http://127.0.0.1/callback"
    )
    # False, and never a ValueError from parsing.
    assert app.is_valid_redirect_uri(uri) is False


def test_redirect_exact_match_allows_a_preregistered_custom_scheme():
    # `_is_allowed_redirect_uri` would refuse this one, so it can only match
    # exactly.
    app = OAuthApplication(redirect_uris="com.example.app:/cb")
    assert app.is_valid_redirect_uri("com.example.app:/cb")
    assert not app.is_valid_redirect_uri("com.example.app:/cb2")
    assert not app.is_valid_redirect_uri("com.example.app:/")


@cases(
    case("http://127.0.0.1:3000.evil.com/callback", id="hostname after colon"),
    case("http://127.0.0.1:abc/callback", id="letters"),
    case("http://127.0.0.1:99999/callback", id="out of range"),
)
def test_redirect_loopback_rejects_an_invalid_port(uri):
    app = OAuthApplication(redirect_uris="http://127.0.0.1/callback")
    assert app.is_valid_redirect_uri(uri) is False


# Redirect URI registration rules
@cases(
    "https://claude.ai/api/mcp/auth_callback",
    "https://app.example.com:8443/cb?tenant=1",
    "http://localhost/callback",
    "http://localhost:3000/callback",
    "http://127.0.0.1:33418/",
    "http://[::1]:5000/callback",
)
def test_allowed_redirect_uri(uri):
    assert _is_allowed_redirect_uri(uri)


@cases(
    case("http://example.com/cb", id="http to a non-loopback host"),
    case("http://localhost.example.com/cb", id="loopback as a prefix"),
    case("com.example.app:/cb", id="custom scheme"),
    case("javascript:alert(1)", id="javascript"),
    case("https://example.com/cb#frag", id="fragment"),
    case("https://example.com/cb https://evil.com/cb", id="space"),
    case("https://example.com/cb\n", id="newline"),
    case("https://ex\u00e4mple.com/cb", id="non-ASCII"),
    case("https://example.com\\@evil.com/cb", id="backslash"),
    case("https://user@example.com/cb", id="userinfo"),
    case("http://evil.com@localhost/cb", id="userinfo before loopback"),
    case("https://[x]/cb", id="malformed bracketed host"),
    case("https://example.com]/cb", id="unmatched bracket"),
    case("https:///cb", id="missing host"),
    case("https://:443/cb", id="port without host"),
    case("https:example.com/cb", id="no authority"),
    case("", id="empty"),
)
def test_disallowed_redirect_uri(uri):
    # False, and never a ValueError from parsing.
    assert _is_allowed_redirect_uri(uri) is False


# Client names
@cases(
    case("Claude", "Claude", id="unchanged"),
    case("  Claude \t\n  Code  ", "Claude Code", id="whitespace collapsed"),
    case("Claude\u00a0\u2003Code", "Claude Code", id="unicode spaces collapsed"),
    case("Claude\u202e", "Claude", id="right-to-left override"),
    case("\u2066Claude\u2069", "Claude", id="isolates"),
    case("Cla\u200bu\u00adde", "Claude", id="zero-width space and soft hyphen"),
    case("Claude\x00\x07\x1b\x7f", "Claude", id="control characters"),
    case(
        "Zo\u00eb's \u5ba2\u6237\u7aef",
        "Zo\u00eb's \u5ba2\u6237\u7aef",
        id="letters kept",
    ),
    case("x" * 300, "x" * 100, id="truncated to 100"),
    case("\u202e" * 200 + "Claude", "Claude", id="truncated after cleaning"),
    case("", "", id="empty"),
    case("\u202e\u200b \x00", "", id="nothing visible"),
    case(None, "", id="None"),
    case(42, "", id="number"),
    case(["Claude"], "", id="list"),
    case({"name": "Claude"}, "", id="dict"),
    case(b"Claude", "", id="bytes"),
)
def test_clean_client_name(name, expected):
    assert _clean_client_name(name) == expected


# Authorization response URL
@cases(
    (
        "https://app.example.com/cb",
        {"code": "abc", "state": "xyz"},
        "https://app.example.com/cb?code=abc&state=xyz",
    ),
    (
        "https://app.example.com/cb?tenant=1",
        {"code": "abc"},
        "https://app.example.com/cb?tenant=1&code=abc",
    ),
    (
        "http://localhost:3000/callback",
        {"error": "access_denied", "state": "", "iss": "https://testserver"},
        "http://localhost:3000/callback?error=access_denied&iss=https%3A%2F%2Ftestserver",
    ),
    (
        "https://app.example.com/cb",
        {"state": "a b&c=d'\"<>#"},
        "https://app.example.com/cb?state=a+b%26c%3Dd%27%22%3C%3E%23",
    ),
    (
        "com.example.app:/cb",
        {"code": "abc"},
        "com.example.app:/cb?code=abc",
    ),
)
def test_with_query(redirect_uri, params, expected):
    assert _with_query(redirect_uri, params) == expected


# Token hashing
def test_token_hash_is_stable_and_not_plaintext():
    assert _hash_token("abc") == _hash_token("abc")
    assert _hash_token("abc") != "abc"
    assert len(_hash_token("abc")) == 64  # sha256 hex


def test_token_hash_accepts_non_ascii():
    # A non-ASCII value can't be a token this server issued. It hashes to
    # something that matches no row, where encoding as ASCII would raise.
    assert len(_hash_token("t\u00f6k\u00e9n-\U0001f511")) == 64
