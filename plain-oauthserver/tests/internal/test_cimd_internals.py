"""Unit tests for the Client ID Metadata Document checks below the HTTP contract.

Covers the client_id URL rules, address classification, DNS resolution,
Cache-Control handling, and document validation. The network fetch is in
`test_cimd_fetch.py`.
"""

import ipaddress
import socket
import threading
import time
from typing import Any

from oauth_cimd_helpers import (
    CHATGPT_DOCUMENT,
    CHATGPT_REDIRECT,
    CHATGPT_URL,
    CLAUDE_CODE_DOCUMENT,
    CLAUDE_CODE_URL,
    CLAUDE_DOCUMENT,
    CLAUDE_REDIRECT,
    CLAUDE_URL,
    VSCODE_DOCUMENT,
    VSCODE_URL,
)
from plain.oauthserver import cimd
from plain.oauthserver.cimd import (
    MAX_CACHE_SECONDS,
    MIN_CACHE_SECONDS,
    ClientMetadataError,
    cache_ttl_seconds,
    is_client_id_url,
    is_public_address,
    resolve_public_addresses,
    validate_client_id_url,
    validate_metadata_document,
)
from plain.testing import case, cases, patch, raises

# -- client_id URL rules --


def test_client_id_url_detection():
    assert is_client_id_url(CLAUDE_URL)
    assert not is_client_id_url("a1b2c3d4e5f6")
    assert not is_client_id_url("http://example.com/client")


@cases(
    CLAUDE_URL,
    CHATGPT_URL,
    VSCODE_URL,
    "https://example.com/client",
    "https://example.com:8443/oauth/client.json",
    "https://example.com/oauth-client-metadata.json",
    "https://sub.domain.example.com/a/b/c",
    "https://" + "a" * 63 + ".com/client",
)
def test_client_id_url_accepted(url):
    # Returned unchanged: the URL is compared and stored as written.
    assert validate_client_id_url(url) == url


@cases(
    ("http://example.com/client", "must use https"),
    ("HTTPS://example.com/client", "must use https"),
    ("https://example.com", "must have a path"),
    ("https://example.com/", "must have a path"),
    ("https://example.com/a/../client", "dot segments"),
    ("https://example.com/a/%2e%2e/client", "dot segments"),
    ("https://example.com/a/%2E%2E/client", "dot segments"),
    ("https://example.com/a/.%2e/client", "dot segments"),
    ("https://example.com/./client", "dot segments"),
    ("https://example.com/client/..", "dot segments"),
    ("https://user:pw@example.com/client", "credentials"),
    ("https://user@example.com/client", "credentials"),
    ("https://example.com/client#frag", "fragment"),
    ("https://example.com/client?x=1", "query string"),
    ("https://93.184.216.34/client", "not an IP address"),
    ("https://127.0.0.1/client", "not an IP address"),
    ("https://[2606:4700::1111]/client", "not an IP address"),
    ("https://[::1]/client", "not an IP address"),
    ("https://localhost/client", "public hostname"),
    ("https://localhost./client", "public hostname"),
    ("https://app.localhost/client", "public hostname"),
    ("https://client.local/metadata", "public hostname"),
    ("https://client.internal/metadata", "public hostname"),
    ("https://printer.lan/metadata", "public hostname"),
    ("https://router.home.arpa/metadata", "public hostname"),
    ("https://nas.home/metadata", "public hostname"),
    ("https://wiki.corp/metadata", "public hostname"),
    ("https://app.test/metadata", "public hostname"),
    ("https://app.invalid/metadata", "public hostname"),
    ("https://app.example/metadata", "public hostname"),
    ("https://intranet/client", "public hostname"),
    ("https://exämple.com/x", "must be ASCII"),
    ("https://example.com/clié", "must be ASCII"),
    ("https://[evil.com]/x", "malformed"),
    ("https://evil.com]/x", "malformed"),
    ("https://[::1/x", "malformed"),
    ("https:///x", "must have a host"),
    ("https://example.com/cli ent", "whitespace"),
    ("https://example.com/cli\tent", "whitespace"),
    ("https://example.com/client\n", "whitespace"),
    ("https://example.com/cli\x00ent", "control characters"),
    ("https://example.com/cli\x7fent", "control characters"),
    ("https://example.com/cli\\ent", "backslashes"),
    ("https://example.com\\@evil.com/client", "backslashes"),
    ("https://example.com:99999/client", "malformed"),
    ("https://example.com:abc/client", "malformed"),
    ("https://example.com:0/client", "invalid port"),
    ("https://example.com/" + "x" * 2048, "too long"),
    # An HTTP client drops ";params" from the path and fetches another URL.
    ("https://example.com/client;v=1", "semicolon"),
    ("https://example.com;evil.com/client", "semicolon"),
    ("https://" + "a" * 64 + ".com/client", "invalid hostname"),
    ("https://example..com/client", "invalid hostname"),
    ("https://.example.com/client", "invalid hostname"),
    (
        "https://" + ".".join(["a" * 63] * 4) + ".com/client",  # 259 characters
        "invalid hostname",
    ),
)
def test_client_id_url_rejected(url, reason):
    # Always ClientMetadataError, including where urlsplit raises ValueError.
    with raises(ClientMetadataError, match=reason) as caught:
        validate_client_id_url(url)
    assert not caught.exception.transient


def test_client_id_url_length_limit_is_inclusive():
    prefix = "https://example.com/"
    at_limit = prefix + "x" * (cimd.MAX_CLIENT_ID_LENGTH - len(prefix))
    assert validate_client_id_url(at_limit) == at_limit
    with raises(ClientMetadataError, match="too long"):
        validate_client_id_url(at_limit + "x")


# -- Address classification --


@cases(
    "127.0.0.1",
    "10.0.0.1",
    "172.16.5.5",
    "192.168.1.1",
    "169.254.169.254",  # cloud metadata
    "100.64.0.1",  # carrier-grade NAT
    "0.0.0.0",
    "192.0.2.1",  # documentation
    "224.0.0.1",  # multicast
    "255.255.255.255",
    "::1",
    "::",
    "fc00::1",  # unique local
    "fe80::1",  # link local
    "ff02::1",  # multicast
    "2001:db8::1",  # documentation
    "::ffff:10.0.0.1",  # IPv4-mapped
    "::ffff:127.0.0.1",  # IPv4-mapped
    "2002:0a00:0001::",  # 6to4 wrapping 10.0.0.1
    "64:ff9b::a00:1",  # NAT64 wrapping 10.0.0.1
    "64:ff9b::7f00:1",  # NAT64 wrapping 127.0.0.1
    "::7f00:1",  # IPv4-compatible 127.0.0.1
    "::a00:1",  # IPv4-compatible 10.0.0.1
    "::ffff:0:7f00:1",  # SIIT 127.0.0.1
    "fec0::1",  # deprecated site-local
    "64:ff9b:1::a00:1",  # local-use NAT64 wrapping 10.0.0.1
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
)
def test_address_blocked(address):
    assert not is_public_address(ipaddress.ip_address(address))


@cases(
    "93.184.216.34",
    "160.79.104.1",  # Claude's egress range
    "2606:4700::1111",
    "::ffff:93.184.216.34",  # IPv4-mapped
    "64:ff9b::5db8:d822",  # NAT64 wrapping 93.184.216.34
)
def test_address_allowed(address):
    assert is_public_address(ipaddress.ip_address(address))


# -- DNS resolution --


def address_info(address: str, port: int = 443) -> tuple[Any, ...]:
    """One `socket.getaddrinfo` answer."""
    if ":" in address:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))


def resolve_with_answers(*addresses: str) -> list[str]:
    """`resolve_public_addresses` with the resolver answering `addresses`."""
    answers = [address_info(address) for address in addresses]
    with patch(cimd, "_getaddrinfo_within", lambda host, port, timeout: answers):
        return resolve_public_addresses(host="example.com", port=443, timeout=5.0)


def test_resolution_keeps_resolver_order_and_drops_duplicates():
    addresses = resolve_with_answers(
        "2606:4700::1111",
        "93.184.216.34",
        "2606:4700::1111",
        "93.184.216.34",
        "160.79.104.1",
    )
    assert addresses == ["2606:4700::1111", "93.184.216.34", "160.79.104.1"]


def test_resolution_passes_host_port_and_timeout_to_the_lookup():
    seen = []

    def lookup(host, port, timeout):
        seen.append((host, port, timeout))
        return [address_info("93.184.216.34", port)]

    with patch(cimd, "_getaddrinfo_within", lookup):
        resolve_public_addresses(host="example.com", port=8443, timeout=1.5)
    assert seen == [("example.com", 8443, 1.5)]


@cases(
    case(("93.184.216.34", "10.0.0.5"), id="private last"),
    case(("10.0.0.5", "93.184.216.34"), id="private first"),
    case(("2606:4700::1111", "::1"), id="ipv6 loopback"),
    case(("93.184.216.34", "::ffff:169.254.169.254"), id="mapped metadata"),
    case(("127.0.0.1",), id="only loopback"),
)
def test_resolution_requires_every_answer_to_be_public(addresses):
    with raises(ClientMetadataError, match="Could not fetch") as caught:
        resolve_with_answers(*addresses)
    assert not caught.exception.transient


def test_resolution_handles_scoped_link_local_answer():
    # getaddrinfo reports link-local IPv6 with a "%scope" suffix that
    # ipaddress can't parse.
    with raises(ClientMetadataError, match="Could not fetch"):
        resolve_with_answers("fe80::1%en0")


def test_resolution_with_no_answers_fails():
    with raises(ClientMetadataError, match="Could not fetch"):
        resolve_with_answers()


def test_non_public_and_unresolvable_hosts_get_the_same_message():
    # The message is shown on the consent screen. If the two differed, it
    # would reveal which internal hostnames exist.
    def unresolvable(host, port, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")

    def internal(host, port, **kwargs):
        return [address_info("10.0.0.5")]

    with (
        patch(socket, "getaddrinfo", unresolvable),
        raises(ClientMetadataError) as unresolvable_error,
    ):
        resolve_public_addresses(host="intranet.corp.net", port=443, timeout=5.0)
    with (
        patch(socket, "getaddrinfo", internal),
        raises(ClientMetadataError) as internal_error,
    ):
        resolve_public_addresses(host="intranet.corp.net", port=443, timeout=5.0)

    message = str(unresolvable_error.exception)
    assert message == str(internal_error.exception)
    assert message == "Could not fetch the client's metadata document"
    assert unresolvable_error.exception.transient is False
    assert internal_error.exception.transient is False


@cases(
    case(socket.gaierror(socket.EAI_AGAIN, "try again"), True, id="EAI_AGAIN"),
    case(socket.gaierror(socket.EAI_NONAME, "not known"), False, id="EAI_NONAME"),
    case(socket.gaierror(socket.EAI_FAIL, "failed"), False, id="EAI_FAIL"),
    case(OSError("network is unreachable"), False, id="OSError"),
    # getaddrinfo raises this for a hostname it can't IDNA-encode.
    case(UnicodeError("label too long"), False, id="UnicodeError"),
)
def test_lookup_error_is_transient_only_when_the_resolver_says_try_again(
    error, transient
):
    def failing(host, port, **kwargs):
        raise error

    with (
        patch(socket, "getaddrinfo", failing),
        raises(ClientMetadataError, match="Could not fetch") as caught,
    ):
        resolve_public_addresses(host="example.com", port=443, timeout=5.0)
    assert caught.exception.transient is transient


def test_lookup_uses_getaddrinfo_answers():
    seen = []

    def getaddrinfo(host, port, **kwargs):
        seen.append((host, port, kwargs))
        return [address_info("2606:4700::1111"), address_info("93.184.216.34")]

    with patch(socket, "getaddrinfo", getaddrinfo):
        addresses = resolve_public_addresses(host="example.com", port=443, timeout=5.0)
    assert addresses == ["2606:4700::1111", "93.184.216.34"]
    assert seen == [("example.com", 443, {"type": socket.SOCK_STREAM})]


def test_lookup_that_never_answers_stops_at_the_timeout():
    release = threading.Event()

    def never_answers(host, port, **kwargs):
        release.wait(10)
        return []

    started = time.monotonic()
    try:
        with (
            patch(socket, "getaddrinfo", never_answers),
            raises(ClientMetadataError, match="Could not fetch") as caught,
        ):
            resolve_public_addresses(host="example.com", port=443, timeout=0.1)
    finally:
        release.set()
    assert time.monotonic() - started < 2
    # A lookup that timed out may work next time.
    assert caught.exception.transient


# -- Cache-Control --


@cases(
    ("", 3600),
    ("public", 3600),
    ("public, max-age=60", 300),
    ("max-age=0", 300),
    ("max-age=7200", 7200),
    ("MAX-AGE=7200", 7200),
    ("max-age=999999", 86400),
    ("max-age=7200, s-maxage=600", 600),
    ("no-store", 3600),
    ("no-cache, max-age=7200", 3600),
    ("max-age=abc", 3600),
    ("max-age=-5", 3600),
    ("max-age=", 3600),
    ('max-age="900"', 900),
    (" max-age = 900 ", 900),
    ("max-age=9999999999", 86400),  # 10 digits is the longest value read
    ("max-age=99999999999", 3600),
    ("max-age=" + "9" * 5000, 3600),  # past int()'s digit limit
)
def test_cache_ttl(header, expected):
    assert cache_ttl_seconds(header) == expected


@cases(
    case("max-age=\u00b2", id="superscript two"),
    case("s-maxage=\u00b9\u00b3", id="superscript one and three"),
)
def test_cache_ttl_never_raises_on_a_non_decimal_digit(header):
    # The header comes from the client's server, and response headers are
    # decoded as latin-1, which includes the superscript digits.
    assert MIN_CACHE_SECONDS <= cache_ttl_seconds(header) <= MAX_CACHE_SECONDS


# -- Document validation --


def test_claude_document():
    metadata = validate_metadata_document(url=CLAUDE_URL, document=CLAUDE_DOCUMENT)
    assert metadata.name == "Claude"
    assert metadata.redirect_uris == [CLAUDE_REDIRECT]


def test_claude_code_document_keeps_portless_loopback_uris():
    metadata = validate_metadata_document(
        url=CLAUDE_CODE_URL, document=CLAUDE_CODE_DOCUMENT
    )
    assert metadata.name == "Claude Code"
    assert metadata.redirect_uris == [
        "http://localhost/callback",
        "http://127.0.0.1/callback",
    ]


def test_chatgpt_document_is_accepted():
    # ChatGPT asks for private_key_jwt but lists "none" as supported, which
    # is the method this server uses. Its jwks_uri is ignored.
    metadata = validate_metadata_document(url=CHATGPT_URL, document=CHATGPT_DOCUMENT)
    assert metadata.name == "ChatGPT"
    assert metadata.redirect_uris == [CHATGPT_REDIRECT]


def test_vscode_document_is_accepted():
    metadata = validate_metadata_document(url=VSCODE_URL, document=VSCODE_DOCUMENT)
    assert metadata.name == "Visual Studio Code"
    assert metadata.redirect_uris == [
        "http://127.0.0.1:33418/",
        "https://vscode.dev/redirect",
    ]


def test_optional_fields_may_be_absent():
    document = {
        "client_id": CLAUDE_URL,
        "client_name": "Minimal",
        "redirect_uris": ["https://claude.ai/cb"],
    }
    metadata = validate_metadata_document(url=CLAUDE_URL, document=document)
    assert metadata.name == "Minimal"
    assert metadata.redirect_uris == ["https://claude.ai/cb"]


def document_with_auth_methods(fields: dict[str, Any]) -> dict[str, Any]:
    """Claude's document with its token endpoint auth fields replaced by `fields`."""
    document = {
        key: value
        for key, value in CLAUDE_DOCUMENT.items()
        if not key.startswith("token_endpoint_auth_method")
    }
    return {**document, **fields}


@cases(
    case({}, id="neither field"),
    case({"token_endpoint_auth_method": "none"}, id="singular none"),
    case({"token_endpoint_auth_methods_supported": ["none"]}, id="plural none"),
    case(
        {"token_endpoint_auth_methods_supported": ["private_key_jwt", "none"]},
        id="plural includes none",
    ),
    case(
        {
            "token_endpoint_auth_method": "private_key_jwt",
            "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        },
        id="singular private_key_jwt with none in plural",
    ),
)
def test_auth_methods_accepted(fields):
    document = document_with_auth_methods(fields)
    metadata = validate_metadata_document(url=CLAUDE_URL, document=document)
    assert metadata.name == "Claude"


@cases(
    case(
        {"token_endpoint_auth_method": "private_key_jwt"},
        "only supports public clients",
        id="singular private_key_jwt only",
    ),
    case(
        {"token_endpoint_auth_methods_supported": ["private_key_jwt"]},
        "only supports public clients",
        id="plural private_key_jwt only",
    ),
    case(
        {
            "token_endpoint_auth_method": "private_key_jwt",
            "token_endpoint_auth_methods_supported": ["private_key_jwt"],
        },
        "only supports public clients",
        id="both private_key_jwt only",
    ),
    case(
        {"token_endpoint_auth_method": "tls_client_auth"},
        "only supports public clients",
        id="singular tls_client_auth",
    ),
    # A document is public, so a secret-based method is refused even when
    # "none" is offered too.
    case(
        {"token_endpoint_auth_method": "client_secret_basic"},
        "client secret method",
        id="singular client_secret_basic",
    ),
    case(
        {"token_endpoint_auth_methods_supported": ["none", "client_secret_post"]},
        "client secret method",
        id="plural client_secret_post beside none",
    ),
    case(
        {
            "token_endpoint_auth_method": "none",
            "token_endpoint_auth_methods_supported": ["none", "client_secret_jwt"],
        },
        "client secret method",
        id="plural client_secret_jwt with singular none",
    ),
    case(
        {"token_endpoint_auth_method": None},
        "only supports public clients",
        id="singular null",
    ),
    case(
        {"token_endpoint_auth_methods_supported": []},
        "only supports public clients",
        id="plural empty",
    ),
    case(
        {
            "token_endpoint_auth_method": "tls_client_auth",
            "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        },
        "must be one of token_endpoint_auth_methods_supported",
        id="singular not in plural",
    ),
    case(
        {"token_endpoint_auth_methods_supported": "none"},
        "token_endpoint_auth_methods_supported must be a list",
        id="plural is a string",
    ),
    case(
        {"token_endpoint_auth_methods_supported": ["none", 5]},
        "token_endpoint_auth_methods_supported must be a list",
        id="plural has a non-string",
    ),
    case(
        {"token_endpoint_auth_methods_supported": None},
        "token_endpoint_auth_methods_supported must be a list",
        id="plural null",
    ),
)
def test_auth_methods_rejected(fields, reason):
    document = document_with_auth_methods(fields)
    with raises(ClientMetadataError, match=reason):
        validate_metadata_document(url=CLAUDE_URL, document=document)


PUBLIC_JWK = {
    "kty": "EC",
    "crv": "P-256",
    "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
    "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
}


@cases(
    case({"jwks_uri": "https://claude.ai/oauth/jwks.json"}, id="jwks_uri"),
    case({"jwks": {"keys": [PUBLIC_JWK]}}, id="jwks with a public key"),
    case({"jwks": {"keys": []}}, id="jwks with no keys"),
)
def test_public_keys_are_accepted_and_ignored(fields):
    document = {**CLAUDE_DOCUMENT, **fields}
    metadata = validate_metadata_document(url=CLAUDE_URL, document=document)
    assert metadata.name == "Claude"


@cases(
    case(
        {
            "jwks": {"keys": [PUBLIC_JWK]},
            "jwks_uri": "https://claude.ai/oauth/jwks.json",
        },
        "both jwks and jwks_uri",
        id="jwks and jwks_uri",
    ),
    case(
        {"jwks": {"keys": [{**PUBLIC_JWK, "d": "private-exponent"}]}},
        "private key material",
        id="private key",
    ),
    case(
        {"jwks": {"keys": [PUBLIC_JWK, {"kty": "oct", "k": "shared-secret"}]}},
        "private key material",
        id="symmetric key",
    ),
)
def test_key_material_rejected(fields, reason):
    document = {**CLAUDE_DOCUMENT, **fields}
    with raises(ClientMetadataError, match=reason):
        validate_metadata_document(url=CLAUDE_URL, document=document)


def test_extra_grant_types_are_ignored():
    document = {
        **CLAUDE_DOCUMENT,
        "grant_types": [
            "urn:ietf:params:oauth:grant-type:device_code",
            "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "client_credentials",
            "authorization_code",
        ],
        "response_types": ["code id_token", "code"],
    }
    metadata = validate_metadata_document(url=CLAUDE_URL, document=document)
    assert metadata.redirect_uris == [CLAUDE_REDIRECT]


@cases(
    # U+202E (right-to-left override) can make one name render as another.
    case("Claude\u202e", "Claude", id="bidi override"),
    case("\u202eedualC\u202c", "edualC", id="bidi override pair"),
    case("Cla\u200bude", "Claude", id="zero-width space"),
    case("Claude\x00\x07\x1b", "Claude", id="control characters"),
    case("  Claude \t\n  Code  ", "Claude Code", id="whitespace"),
    case("Claude\u00a0\u2003Code", "Claude Code", id="unicode spaces"),
    case("Zoë's 客户端", "Zoë's 客户端", id="non-ASCII letters kept"),
)
def test_client_name_is_cleaned(client_name, expected):
    document = {**CLAUDE_DOCUMENT, "client_name": client_name}
    metadata = validate_metadata_document(url=CLAUDE_URL, document=document)
    assert metadata.name == expected


def test_client_name_is_truncated():
    document = {**CLAUDE_DOCUMENT, "client_name": "x" * 300}
    name = validate_metadata_document(url=CLAUDE_URL, document=document).name
    assert name == "x" * 100


@cases(
    ({"client_id": "https://claude.ai/oauth/other"}, "does not match"),
    ({"client_id": CLAUDE_URL + "/"}, "does not match"),
    ({"client_id": CLAUDE_URL.upper()}, "does not match"),
    ({"client_id": None}, "does not match"),
    ({"client_name": ""}, "must have a client_name"),
    ({"client_name": None}, "must have a client_name"),
    ({"client_name": ["Claude"]}, "must have a client_name"),
    ({"client_name": "   "}, "must have a client_name"),
    ({"client_name": "\u202e\u200b\x00"}, "must have a client_name"),
    ({"redirect_uris": []}, "redirect_uris must be a non-empty list of strings"),
    ({"redirect_uris": None}, "redirect_uris must be a non-empty list of strings"),
    (
        {"redirect_uris": "https://claude.ai/cb"},
        "redirect_uris must be a non-empty list of strings",
    ),
    (
        {"redirect_uris": ["https://claude.ai/cb", 5]},
        "redirect_uris must be a non-empty list of strings",
    ),
    ({"redirect_uris": ["http://claude.ai/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["javascript:alert(1)"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["claude://callback"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claude.ai/cb https://evil/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claude.ai/cb#frag"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claudé.ai/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claude.ai\\@evil.com/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claude.ai@evil.com/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://[x]/cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https:///cb"]}, "HTTPS or loopback"),
    ({"redirect_uris": ["https://claude.ai/" + "x" * 2000]}, "too long"),
    ({"client_secret": "shh"}, "client secret"),
    ({"client_secret_expires_at": 0}, "client secret"),
    ({"grant_types": ["refresh_token"]}, "must include authorization_code"),
    ({"grant_types": "authorization_code"}, "must include authorization_code"),
    ({"grant_types": []}, "must include authorization_code"),
    ({"response_types": ["token"]}, "must include code"),
    ({"response_types": "code"}, "must include code"),
)
def test_document_rejected(changes, reason):
    document = {**CLAUDE_DOCUMENT, **changes}
    with raises(ClientMetadataError, match=reason) as caught:
        validate_metadata_document(url=CLAUDE_URL, document=document)
    # An invalid document is not worth retrying.
    assert not caught.exception.transient
