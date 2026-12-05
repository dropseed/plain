"""Client ID Metadata Documents (CIMD).

A `client_id` may be an HTTPS URL pointing at a small JSON document the client
hosts on its own domain (draft-ietf-oauth-client-id-metadata-document, adopted
by MCP as SEP-991). Instead of registering, the client presents the URL; we
fetch the document, check that it claims that exact URL as its `client_id`,
and use its `redirect_uris` as the registration. Claude, Claude Code, ChatGPT,
and VS Code all do this when the server advertises support.

The risk of this feature is that it makes the server fetch an attacker-chosen
URL, so the fetch is deliberately narrow:

- HTTPS only, ASCII hostnames only, no IP literals, no redirects followed.
- The connection is made by `_GuardedNetworkBackend`, which resolves the host
  itself and connects only to addresses that are publicly routable. The check
  and the connection use the same addresses, so DNS rebinding can't swap one
  in between.
- One deadline covers the whole fetch: DNS, connect, TLS, headers, and body.
- The body is read undecoded (`Accept-Encoding: identity`, and any other
  `Content-Encoding` is refused) and capped at 5 KB.
- Only a few fetches run at once per process.

Fetched documents are stored on the `OAuthApplication` row keyed by the URL —
one row per client product, not per install — with a TTL from the document's
`Cache-Control`. When a refetch fails transiently (timeout, connection error,
5xx), the last good copy keeps being served for a grace period, because
Claude's metadata endpoints have had outages.
"""

import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

import httpcore
from plain.runtime import settings
from plain.utils import timezone

from .models import (
    OAuthApplication,
    _clean_client_name,
    _validate_redirect_uris,
)

logger = logging.getLogger(__name__)

# Every reason a fetch didn't get a response shares this message, so a
# client_id can't be used to learn which hosts exist or answer.
_FETCH_FAILED = "Could not fetch the client's metadata document"

# Loading the CA bundle is slow, and one context is safe to share.
_SSL_CONTEXT = ssl.create_default_context()

# Draft -03 recommends a 5 KB read cap. Claude's document is ~350 bytes.
MAX_DOCUMENT_BYTES = 5 * 1024

# Total time allowed for a fetch: DNS, connect, TLS, response headers, and body.
FETCH_DEADLINE_SECONDS = 5.0

# Fetches allowed at once in one process. When they're all busy, a new one
# fails immediately rather than waiting.
MAX_CONCURRENT_FETCHES = 8

# The document's Cache-Control is honored within these bounds. No directive
# (or no-store / no-cache) gets the default.
MIN_CACHE_SECONDS = 5 * 60
MAX_CACHE_SECONDS = 24 * 60 * 60
DEFAULT_CACHE_SECONDS = 60 * 60

# After the stored document expires, a transient refetch failure keeps serving
# it for this long, measured from the last successful fetch.
STALE_GRACE_PERIOD = timedelta(days=7)

# While serving a stored document through a failure, wait this long before
# trying the client's URL again.
REFETCH_BACKOFF = timedelta(minutes=5)

MAX_CLIENT_ID_LENGTH = 2048

# Hosts under these TLDs are never public (RFC 2606, RFC 6761, RFC 8375), so a
# URL naming one is rejected before any DNS lookup. The address check is the
# real guard; this only avoids pointless lookups.
_NON_PUBLIC_TLDS = {
    "localhost",
    "local",
    "test",
    "invalid",
    "example",
    "internal",
    "lan",
    "home",
    "corp",
    "arpa",
}

_USER_AGENT = "plain.oauthserver (+https://plainframework.com)"

# Global unicast IPv6. Everything outside it (IPv4-compatible ::/96, SIIT
# ::ffff:0:0:0/96, deprecated site-local fec0::/10, local-use NAT64
# 64:ff9b:1::/48, ...) is refused, because `is_global` alone lets some of
# those through.
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")

# Well-known NAT64 (RFC 6052). DNS64 resolvers on IPv6-only hosts answer with
# these, so they're allowed when the IPv4 address inside is public.
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")

_fetch_slots = threading.BoundedSemaphore(MAX_CONCURRENT_FETCHES)


class ClientMetadataError(Exception):
    """A client_id URL or its metadata document can't be used.

    The message is safe to show to the end user on the consent screen — it
    names what was wrong, never the fetched content or why a host couldn't be
    reached. `transient` marks failures worth retrying (timeouts, connection
    errors, 5xx) as opposed to a document that is missing or invalid.
    """

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class ClientMetadata:
    """What we keep from a validated document."""

    name: str
    redirect_uris: list[str]


def is_client_id_url(client_id: str) -> bool:
    """Whether a client_id is a metadata-document URL rather than a registered id."""
    return client_id.startswith("https://")


def is_client_id_url_allowed(client_id: str) -> bool:
    """Whether the settings let this URL client_id be used at all.

    Checked at the authorization endpoint before any fetch, and at the token
    endpoint so that turning the feature off (or narrowing the allowed hosts)
    also stops refreshes for clients that were already stored.
    """
    if not settings.OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS:
        return False
    allowed_hosts = settings.OAUTH_SERVER_CLIENT_ID_METADATA_ALLOWED_HOSTS
    if allowed_hosts is None:
        return True
    try:
        host = urlsplit(client_id).hostname
    except ValueError:
        return False
    return host in allowed_hosts


def validate_client_id_url(client_id: str) -> str:
    """Enforce the draft's Client Identifier URL rules before we go anywhere near it.

    Returns the URL unchanged — it's compared and stored by simple string
    comparison, never normalized.
    """
    if len(client_id) > MAX_CLIENT_ID_LENGTH:
        raise ClientMetadataError("client_id URL is too long")
    if not client_id.startswith("https://"):
        raise ClientMetadataError("client_id URL must use https")
    if not client_id.isascii():
        raise ClientMetadataError("client_id URL must be ASCII")
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in client_id):
        raise ClientMetadataError(
            "client_id URL must not contain whitespace, control characters, or backslashes"
        )
    if "#" in client_id:
        raise ClientMetadataError("client_id URL must not contain a fragment")
    if "?" in client_id:
        raise ClientMetadataError("client_id URL must not contain a query string")
    if ";" in client_id:
        # The HTTP client would drop ";params" from the path and fetch a
        # different URL than the one the document has to claim.
        raise ClientMetadataError("client_id URL must not contain a semicolon")

    try:
        split = urlsplit(client_id)
        host = split.hostname
        port = split.port
    except ValueError:
        raise ClientMetadataError("client_id URL is malformed") from None
    if "@" in split.netloc:
        raise ClientMetadataError("client_id URL must not contain credentials")
    if port is not None and not 1 <= port <= 65535:
        raise ClientMetadataError("client_id URL has an invalid port")

    if not host:
        raise ClientMetadataError("client_id URL must have a host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ClientMetadataError(
            "client_id URL must use a hostname, not an IP address"
        )
    labels = host.rstrip(".").split(".")
    if len(labels) < 2 or labels[-1] in _NON_PUBLIC_TLDS:
        raise ClientMetadataError("client_id URL must use a public hostname")
    if len(host) > 253 or any(not 1 <= len(label) <= 63 for label in labels):
        raise ClientMetadataError("client_id URL has an invalid hostname")

    # Check the raw path: a parser that normalizes "." / ".." would hide them.
    if not split.path or split.path == "/":
        raise ClientMetadataError("client_id URL must have a path")
    for segment in split.path.split("/"):
        if unquote(segment) in (".", ".."):
            raise ClientMetadataError("client_id URL must not contain dot segments")

    return client_id


def is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is publicly routable — the only kind we'll connect to."""
    if isinstance(address, ipaddress.IPv6Address):
        # See through the encodings that carry an IPv4 address inside IPv6.
        if address in _NAT64_WELL_KNOWN:
            return is_public_address(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        if address.ipv4_mapped is not None:
            return is_public_address(address.ipv4_mapped)
        if address.sixtofour is not None:
            return is_public_address(address.sixtofour)
        if address.teredo is not None:
            return False
        if address not in _IPV6_GLOBAL_UNICAST:
            return False
    return address.is_global and not address.is_multicast


def _getaddrinfo_within(host: str, port: int, timeout: float) -> list[Any]:
    """`socket.getaddrinfo`, but giving up after `timeout` seconds.

    getaddrinfo has no timeout of its own, so it runs on a daemon thread and
    we stop waiting at the deadline. A lookup that never answers leaves only
    that thread behind, blocked until the system resolver gives up.
    """
    outcome: dict[str, Any] = {}

    def lookup() -> None:
        try:
            outcome["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=lookup, name="oauthserver-cimd-dns", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise ClientMetadataError(_FETCH_FAILED, transient=True)
    if "error" in outcome:
        error = outcome["error"]
        logger.info(
            "Client metadata host did not resolve",
            extra={"host": host, "reason": str(error)},
        )
        # EAI_AGAIN is the resolver saying "try again later".
        transient = (
            isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN
        )
        raise ClientMetadataError(_FETCH_FAILED, transient=transient)
    return outcome["infos"]


def resolve_public_addresses(*, host: str, port: int, timeout: float) -> list[str]:
    """Resolve a hostname, refusing it unless every answer is public.

    Every answer has to pass, not just the one we'll use: a host that mixes a
    public address with an internal one is exactly what a rebinding attack
    looks like. Returns the addresses in resolver order, without duplicates.
    """
    addresses: list[str] = []
    for info in _getaddrinfo_within(host, port, timeout):
        # Link-local IPv6 answers carry a "%scope" suffix ip_address won't parse.
        raw = str(info[4][0]).split("%", 1)[0]
        if not is_public_address(ipaddress.ip_address(raw)):
            logger.warning(
                "Client metadata host resolves to a non-public address",
                extra={"host": host, "address": raw},
            )
            # Same message as an unresolvable host, so the consent screen
            # can't be used to learn which internal names exist.
            raise ClientMetadataError(_FETCH_FAILED)
        if raw not in addresses:
            addresses.append(raw)
    if not addresses:
        raise ClientMetadataError(_FETCH_FAILED)
    return addresses


class _DeadlineStream(httpcore.NetworkStream):
    """A connection whose every read, write, and TLS handshake ends by one deadline.

    httpcore's own timeouts apply to each socket operation separately, so a
    server sending one byte at a time could hold a fetch open indefinitely.
    """

    def __init__(self, stream: httpcore.NetworkStream, deadline: float):
        self._stream = stream
        self._deadline = deadline

    def _timeout(self, timeout: float | None) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ReadTimeout("Client metadata fetch deadline passed")
        return remaining if timeout is None else min(timeout, remaining)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, self._timeout(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, self._timeout(timeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._stream.start_tls(
            ssl_context, server_hostname, self._timeout(timeout)
        )
        return _DeadlineStream(stream, self._deadline)

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _GuardedNetworkBackend(httpcore.NetworkBackend):
    """Opens connections only to checked public addresses, all within one deadline.

    httpcore hands this the hostname from the URL; we resolve it ourselves,
    refuse it unless every address is public, and connect to those addresses
    directly. TLS still verifies the certificate against the hostname, since
    httpcore passes it as the server name.

    `inner` is the backend that actually opens sockets — tests hand in an
    `httpcore.MockBackend`.
    """

    def __init__(
        self, *, deadline: float, inner: httpcore.NetworkBackend | None = None
    ):
        self._deadline = deadline
        self._inner = inner or httpcore.SyncBackend()

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ConnectTimeout("Client metadata fetch deadline passed")
        return remaining

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        addresses = resolve_public_addresses(
            host=host, port=port, timeout=self._remaining()
        )
        last_error: Exception | None = None
        for address in addresses:
            try:
                stream = self._inner.connect_tcp(
                    address,
                    port,
                    timeout=self._remaining(),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_error = exc
                continue
            return _DeadlineStream(stream, self._deadline)
        assert last_error is not None  # addresses is never empty
        raise last_error

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError(
            "Client metadata is never fetched over a socket file"
        )


def cache_ttl_seconds(cache_control: str) -> int:
    """How long to trust a document, from its Cache-Control header, within our bounds."""
    directives: dict[str, str] = {}
    for part in cache_control.split(","):
        name, _, value = part.strip().partition("=")
        directives[name.strip().lower()] = value.strip().strip('"')

    if "no-store" in directives or "no-cache" in directives:
        return DEFAULT_CACHE_SECONDS

    for name in ("s-maxage", "max-age"):
        value = directives.get(name)
        # The length check keeps int() away from absurdly long digit strings.
        if (
            value is not None
            and value.isascii()
            and value.isdigit()
            and len(value) <= 10
        ):
            return max(MIN_CACHE_SECONDS, min(int(value), MAX_CACHE_SECONDS))

    return DEFAULT_CACHE_SECONDS


def fetch_metadata_document(
    url: str, *, network_backend: httpcore.NetworkBackend | None = None
) -> tuple[dict[str, Any], int]:
    """GET a metadata document with the SSRF guard on. Returns (document, ttl seconds).

    `url` must already have passed `validate_client_id_url`.
    `network_backend` exists so tests can hand in an `httpcore.MockBackend`;
    address checks and the deadline apply either way.
    """
    if not _fetch_slots.acquire(blocking=False):
        logger.warning("Client metadata fetch refused, too many in progress")
        raise ClientMetadataError(_FETCH_FAILED, transient=True)
    try:
        return _fetch(url, network_backend=network_backend)
    finally:
        _fetch_slots.release()


def _fetch(
    url: str, *, network_backend: httpcore.NetworkBackend | None
) -> tuple[dict[str, Any], int]:
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    try:
        with (
            httpcore.ConnectionPool(
                ssl_context=_SSL_CONTEXT,
                network_backend=_GuardedNetworkBackend(
                    deadline=deadline, inner=network_backend
                ),
                max_connections=1,
                retries=0,
            ) as pool,
            pool.stream(
                "GET",
                url,
                headers=[
                    (b"Accept", b"application/json"),
                    # Read the body exactly as sent, so the size cap applies to
                    # what we parse. httpcore never decodes; we refuse anything
                    # encoded below.
                    (b"Accept-Encoding", b"identity"),
                    (b"User-Agent", _USER_AGENT.encode("ascii")),
                ],
            ) as response,
        ):
            headers = {
                name.decode("latin-1").lower(): value.decode("latin-1")
                for name, value in response.headers
            }
            status = response.status
            if status != 200:
                # Only 404 and 410 say the document is gone. Anything else
                # (a 403 or a redirect from bot protection, a 5xx) may be a
                # blip in front of a document that still exists.
                raise ClientMetadataError(
                    f"The client's metadata document responded with status {status}",
                    transient=status not in (404, 410),
                )
            encoding = headers.get("content-encoding", "identity").strip().lower()
            if encoding != "identity":
                # A CDN that ignores Accept-Encoding is a configuration
                # problem on the client's side, not a sign the document changed.
                raise ClientMetadataError(
                    "The client's metadata document must not be compressed",
                    transient=True,
                )
            content_type = headers.get("content-type", "").split(";", 1)[0]
            content_type = content_type.strip().lower()
            if content_type != "application/json" and not content_type.endswith(
                "+json"
            ):
                # An HTML challenge page from bot protection lands here.
                raise ClientMetadataError(
                    "The client's metadata document is not JSON", transient=True
                )
            declared_length = headers.get("content-length", "")
            if declared_length.isdigit() and int(declared_length) > MAX_DOCUMENT_BYTES:
                raise ClientMetadataError("The client's metadata document is too large")

            body = bytearray()
            for chunk in response.iter_stream():
                body.extend(chunk)
                if len(body) > MAX_DOCUMENT_BYTES:
                    raise ClientMetadataError(
                        "The client's metadata document is too large"
                    )
    except (
        httpcore.TimeoutException,
        httpcore.NetworkError,
        httpcore.ProtocolError,
    ) as exc:
        logger.info(
            "Client metadata fetch failed",
            extra={"client_id": url, "reason": type(exc).__name__},
        )
        raise ClientMetadataError(_FETCH_FAILED, transient=True) from None

    try:
        document = json.loads(bytes(body))
    except ValueError, RecursionError:
        raise ClientMetadataError(
            "The client's metadata document is not valid JSON"
        ) from None
    if not isinstance(document, dict):
        raise ClientMetadataError(
            "The client's metadata document must be a JSON object"
        )

    return document, cache_ttl_seconds(headers.get("cache-control", ""))


def _string_list(value: object) -> list[str] | None:
    """`value` if it is a list of strings, else None."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def validate_metadata_document(*, url: str, document: dict[str, Any]) -> ClientMetadata:
    """Check a fetched document and pull out what we register.

    The rules are draft -03's plus MCP's: the document must claim this exact
    URL, name itself, list HTTPS-or-loopback redirect URIs, and be usable as a
    public client. Fields this server doesn't act on (`jwks_uri`, `logo_uri`,
    extra grant types like Claude's jwt-bearer) are ignored, not fetched.
    """
    if document.get("client_id") != url:
        raise ClientMetadataError(
            "The client's metadata document has a client_id that does not match its URL"
        )

    if any(key.startswith("client_secret") for key in document):
        raise ClientMetadataError(
            "The client's metadata document must not contain a client secret"
        )

    name = _clean_client_name(document.get("client_name"))
    if not name:
        raise ClientMetadataError(
            "The client's metadata document must have a client_name"
        )

    try:
        redirect_uris = _validate_redirect_uris(document.get("redirect_uris"))
    except ValueError as exc:
        raise ClientMetadataError(str(exc)) from None

    # Draft -03: the plural list is preferred, the singular field is the RFC
    # 7591 one, and neither means "none". This server only does public
    # clients, so "none" has to be on offer — ChatGPT's document offers
    # private_key_jwt and none, and gets none.
    if "token_endpoint_auth_methods_supported" in document:
        methods = _string_list(document["token_endpoint_auth_methods_supported"])
        if methods is None:
            raise ClientMetadataError(
                "token_endpoint_auth_methods_supported must be a list"
            )
        single = document.get("token_endpoint_auth_method")
        if single is not None and single not in methods:
            raise ClientMetadataError(
                "token_endpoint_auth_method must be one of token_endpoint_auth_methods_supported"
            )
    else:
        methods = [document.get("token_endpoint_auth_method", "none")]
    if any(str(method).startswith("client_secret") for method in methods):
        # A document is public, so a shared secret in it would be no secret.
        raise ClientMetadataError(
            "The client's metadata document must not use a client secret method"
        )
    if "none" not in methods:
        raise ClientMetadataError(
            "This server only supports public clients (token_endpoint_auth_method 'none')"
        )

    if "jwks" in document and "jwks_uri" in document:
        raise ClientMetadataError(
            "The client's metadata document must not have both jwks and jwks_uri"
        )
    jwks = document.get("jwks")
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if isinstance(keys, list) and any(
        isinstance(key, dict) and ("d" in key or "k" in key) for key in keys
    ):
        # "d" is a private key, "k" a symmetric one: neither belongs in a public document.
        raise ClientMetadataError(
            "The client's metadata document must not contain private key material"
        )

    if "grant_types" in document:
        grant_types = _string_list(document["grant_types"])
        if grant_types is None or "authorization_code" not in grant_types:
            raise ClientMetadataError("grant_types must include authorization_code")

    if "response_types" in document:
        response_types = _string_list(document["response_types"])
        if response_types is None or "code" not in response_types:
            raise ClientMetadataError("response_types must include code")

    return ClientMetadata(name=name, redirect_uris=redirect_uris)


def resolve_client_metadata(client_id: str) -> OAuthApplication:
    """The one entry point: a URL client_id in, a current `OAuthApplication` out.

    Uses the stored row while it's fresh and refetches when it has expired.
    A transient refetch failure serves the stored row for a grace period
    (retrying every few minutes); a document that's gone or invalid fails at
    once. Raises `ClientMetadataError` when there's nothing usable.

    The caller checks `is_client_id_url_allowed` first.
    """
    url = validate_client_id_url(client_id)

    application = OAuthApplication.query.get_or_none(
        OAuthApplication.client_id.equals(url)
    )

    now = timezone.now()
    if (
        application is not None
        and application.metadata_expires_at is not None
        and application.metadata_expires_at > now
    ):
        return application

    try:
        document, ttl = fetch_metadata_document(url)
        metadata = validate_metadata_document(url=url, document=document)
    except ClientMetadataError as exc:
        if (
            exc.transient
            and application is not None
            and application.metadata_fetched_at is not None
            and now - application.metadata_fetched_at < STALE_GRACE_PERIOD
        ):
            logger.warning(
                "Client metadata refetch failed, serving the stored document",
                extra={"client_id": url, "reason": str(exc)},
            )
            application.metadata_expires_at = now + REFETCH_BACKOFF
            application.update(fields=["metadata_expires_at"])
            return application
        logger.warning(
            "Client metadata rejected",
            extra={"client_id": url, "reason": str(exc)},
        )
        if not exc.transient and application is not None:
            # The client's document is gone (404/410) or no longer valid. Forget the
            # stored copy so a later outage can't bring it back, and so the
            # token endpoint stops refreshing for this client until a
            # successful fetch (draft -03 §6.2).
            application.metadata_fetched_at = None
            application.metadata_expires_at = None
            application.update(fields=["metadata_fetched_at", "metadata_expires_at"])
        raise

    fields = {
        "name": metadata.name,
        "redirect_uris": " ".join(metadata.redirect_uris),
        "metadata_fetched_at": now,
        "metadata_expires_at": now + timedelta(seconds=ttl),
    }

    if application is None:
        # Two first-time authorizations for the same URL can race here; the
        # unique constraint on client_id makes the loser get the winner's row.
        application, created = OAuthApplication.query.get_or_create(
            client_id=url, defaults=fields
        )
        if created:
            logger.info("Client metadata registered", extra={"client_id": url})
            return application

    if application.redirect_uris != fields["redirect_uris"]:
        logger.info(
            "Client metadata redirect_uris changed",
            extra={"client_id": url, "redirect_uris": fields["redirect_uris"]},
        )
    for field, value in fields.items():
        setattr(application, field, value)
    application.update(fields=list(fields))
    return application
