"""Unit tests for the Client ID Metadata Document fetch.

`fetch_metadata_document` runs against an `httpcore.MockBackend` that replays
raw HTTP response bytes, with DNS resolution stubbed. Everything between the
two is the production code: the guarded backend, the deadline, and httpcore's
HTTP/1.1 parsing.
"""

import gzip
import json
import ssl
import threading
import time
from collections.abc import Iterable
from typing import Any

import httpcore
from oauth_cimd_helpers import CLAUDE_DOCUMENT, CLAUDE_URL
from plain.oauthserver import cimd
from plain.oauthserver.cimd import (
    MAX_DOCUMENT_BYTES,
    ClientMetadataError,
    fetch_metadata_document,
)
from plain.testing import case, cases, patch, raises

# What the stubbed resolver answers. The address is never checked or connected
# to: `resolve_public_addresses` is replaced and the backend is a mock.
RESOLVED_ADDRESS = "203.0.113.10"

CLAUDE_BODY = json.dumps(CLAUDE_DOCUMENT).encode()


def raw_response(
    body: bytes = b"",
    *,
    status: str = "200 OK",
    headers: dict[str, str] | None = None,
    content_length: bool = True,
) -> list[bytes]:
    """The byte chunks of an HTTP/1.1 response, as `httpcore.MockBackend` takes them.

    `Content-Type: application/json` is sent unless `headers` replaces it (a
    value of `""` leaves the header out). Without `content_length` the body
    runs until the connection closes.
    """
    all_headers = {"Content-Type": "application/json", **(headers or {})}
    if content_length:
        all_headers.setdefault("Content-Length", str(len(body)))
    lines = [f"HTTP/1.1 {status}"]
    lines += [f"{name}: {value}" for name, value in all_headers.items() if value]
    head = "\r\n".join(lines).encode("latin-1") + b"\r\n\r\n"
    return [head, body] if body else [head]


def chunked_response(*chunks: bytes) -> list[bytes]:
    """An HTTP/1.1 response whose body uses `Transfer-Encoding: chunked`."""
    response = raw_response(
        headers={"Transfer-Encoding": "chunked"}, content_length=False
    )
    for chunk in chunks:
        response.append(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
    response.append(b"0\r\n\r\n")
    return response


def fetch(
    response: list[bytes] | httpcore.NetworkBackend,
    *,
    url: str = CLAUDE_URL,
    addresses: Iterable[str] = (RESOLVED_ADDRESS,),
) -> tuple[dict[str, Any], int]:
    """Fetch `url` from a backend replaying `response`, with DNS stubbed."""
    backend = httpcore.MockBackend(response) if isinstance(response, list) else response
    with patch(
        cimd,
        "resolve_public_addresses",
        lambda *, host, port, timeout: list(addresses),
    ):
        return fetch_metadata_document(url, network_backend=backend)


class RecordingStream(httpcore.MockStream):
    """A mock connection that records what was written and the TLS server name."""

    def __init__(self, buffer: list[bytes]) -> None:
        super().__init__(buffer)
        self.written = b""
        self.tls_server_hostname: str | None = None

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written += buffer

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        self.tls_server_hostname = server_hostname
        return self


class RecordingBackend(httpcore.MockBackend):
    """A mock backend that records each connection attempt.

    An address in `refuse` raises `refuse_with` instead of connecting.
    """

    def __init__(
        self,
        buffer: list[bytes],
        *,
        refuse: Iterable[str] = (),
        refuse_with: type[Exception] = httpcore.ConnectError,
    ) -> None:
        super().__init__(buffer)
        self.refuse = set(refuse)
        self.refuse_with = refuse_with
        self.attempts: list[tuple[str, int]] = []
        self.streams: list[RecordingStream] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        self.attempts.append((host, port))
        if host in self.refuse:
            raise self.refuse_with("refused")
        stream = RecordingStream(list(self._buffer))
        self.streams.append(stream)
        return stream


class SlowStream(httpcore.MockStream):
    """A mock connection where every read takes `delay` seconds."""

    def __init__(self, buffer: list[bytes], *, delay: float) -> None:
        super().__init__(buffer)
        self.delay = delay

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        time.sleep(self.delay)
        return super().read(max_bytes, timeout)


class SlowBackend(httpcore.MockBackend):
    def __init__(self, buffer: list[bytes], *, delay: float) -> None:
        super().__init__(buffer)
        self.delay = delay

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        return SlowStream(list(self._buffer), delay=self.delay)


# -- Success --


def test_fetch_returns_document_and_cache_control_ttl():
    document, ttl = fetch(
        raw_response(CLAUDE_BODY, headers={"Cache-Control": "public, max-age=600"})
    )
    assert document == CLAUDE_DOCUMENT
    assert ttl == 600


def test_fetch_uses_default_ttl_without_cache_control():
    document, ttl = fetch(raw_response(CLAUDE_BODY))
    assert document == CLAUDE_DOCUMENT
    assert ttl == cimd.DEFAULT_CACHE_SECONDS


def test_fetch_connects_to_the_resolved_address_with_the_hostname_for_tls():
    backend = RecordingBackend(raw_response(CLAUDE_BODY))
    fetch(backend)

    # The connection goes to the checked address, so a second DNS answer
    # can't be swapped in. TLS and the Host header still name the hostname.
    assert backend.attempts == [(RESOLVED_ADDRESS, 443)]
    [stream] = backend.streams
    assert stream.tls_server_hostname == "claude.ai"
    request_lines = stream.written.split(b"\r\n")
    assert request_lines[0] == b"GET /oauth/mcp-oauth-client-metadata HTTP/1.1"
    assert b"Host: claude.ai" in request_lines
    assert b"Accept: application/json" in request_lines
    assert b"Accept-Encoding: identity" in request_lines
    assert b"User-Agent: plain.oauthserver (+https://plainframework.com)" in (
        request_lines
    )


def test_fetch_keeps_a_non_default_port():
    backend = RecordingBackend(raw_response(b"{}"))
    fetch(backend, url="https://example.com:8443/client")
    assert backend.attempts == [(RESOLVED_ADDRESS, 8443)]
    assert b"Host: example.com:8443" in backend.streams[0].written.split(b"\r\n")


def test_fetch_resolves_the_url_host_within_the_deadline():
    seen = []

    def resolve(*, host, port, timeout):
        seen.append((host, port))
        assert 0 < timeout <= cimd.FETCH_DEADLINE_SECONDS
        return [RESOLVED_ADDRESS]

    with patch(cimd, "resolve_public_addresses", resolve):
        fetch_metadata_document(
            CLAUDE_URL, network_backend=httpcore.MockBackend(raw_response(CLAUDE_BODY))
        )
    assert seen == [("claude.ai", 443)]


def test_fetch_reads_a_body_split_across_reads():
    head, body = raw_response(CLAUDE_BODY)
    pieces = [body[i : i + 7] for i in range(0, len(body), 7)]
    document, _ = fetch([head, *pieces])
    assert document == CLAUDE_DOCUMENT


# -- Status --


@cases(
    # Only 404 and 410 say the document is gone. Bot protection in front of a
    # client's site answers with redirects and 4xx too, so those are transient.
    ("301 Moved Permanently", True),
    ("302 Found", True),
    ("304 Not Modified", True),
    ("400 Bad Request", True),
    ("401 Unauthorized", True),
    ("403 Forbidden", True),
    ("404 Not Found", False),
    ("410 Gone", False),
    ("408 Request Timeout", True),
    ("429 Too Many Requests", True),
    ("500 Internal Server Error", True),
    ("502 Bad Gateway", True),
    ("503 Service Unavailable", True),
    ("504 Gateway Timeout", True),
)
def test_fetch_non_200_status(status, transient):
    code = status.split()[0]
    with raises(ClientMetadataError, match=f"responded with status {code}") as caught:
        fetch(raw_response(CLAUDE_BODY, status=status))
    assert caught.exception.transient is transient


def test_fetch_does_not_follow_redirects():
    backend = RecordingBackend(
        raw_response(
            status="302 Found",
            headers={"Location": "https://169.254.169.254/latest/meta-data/"},
        )
    )
    with raises(ClientMetadataError, match="responded with status 302"):
        fetch(backend)
    assert backend.attempts == [(RESOLVED_ADDRESS, 443)]


# -- Encoding and content type --


@cases("gzip", "GZIP", "br", "deflate", "identity, gzip")
def test_fetch_refuses_an_encoded_body(encoding):
    # A compressed body would make the size cap apply to something other than
    # what gets parsed.
    response = raw_response(
        gzip.compress(CLAUDE_BODY), headers={"Content-Encoding": encoding}
    )
    with raises(ClientMetadataError, match="must not be compressed") as caught:
        fetch(response)
    # A CDN ignoring Accept-Encoding doesn't mean the document changed.
    assert caught.exception.transient


def test_fetch_accepts_an_explicit_identity_encoding():
    document, _ = fetch(
        raw_response(CLAUDE_BODY, headers={"Content-Encoding": "identity"})
    )
    assert document == CLAUDE_DOCUMENT


@cases(
    "application/json",
    "application/json; charset=utf-8",
    "Application/JSON",
    "application/oauth-client+json; charset=utf-8",
    "application/cimd+json",
)
def test_fetch_accepts_json_content_types(content_type):
    document, _ = fetch(
        raw_response(CLAUDE_BODY, headers={"Content-Type": content_type})
    )
    assert document["client_name"] == "Claude"


@cases(
    case("text/html", id="text/html"),
    case("text/plain; charset=utf-8", id="text/plain"),
    case("text/json", id="text/json"),
    case("application/jsonp", id="application/jsonp"),
    case("application/octet-stream", id="application/octet-stream"),
    case("", id="missing"),
)
def test_fetch_refuses_other_content_types(content_type):
    response = raw_response(CLAUDE_BODY, headers={"Content-Type": content_type})
    with raises(ClientMetadataError, match="is not JSON") as caught:
        fetch(response)
    # A bot-protection challenge page is HTML, and doesn't mean the document changed.
    assert caught.exception.transient


# -- Size --


def padded_document(size: int) -> bytes:
    """A valid JSON object that is exactly `size` bytes."""
    return b"{" + b" " * (size - 2) + b"}"


def test_fetch_accepts_a_body_at_the_size_limit():
    document, _ = fetch(raw_response(padded_document(MAX_DOCUMENT_BYTES)))
    assert document == {}


def test_fetch_refuses_a_declared_length_over_the_limit():
    # Refused from the header: the two-byte body is never needed.
    response = raw_response(b"{}", headers={"Content-Length": "100000"})
    with raises(ClientMetadataError, match="too large") as caught:
        fetch(response)
    assert not caught.exception.transient


@cases(
    case(raw_response(padded_document(MAX_DOCUMENT_BYTES + 1)), id="content-length"),
    case(
        chunked_response(padded_document(MAX_DOCUMENT_BYTES + 1)),
        id="one chunk",
    ),
    case(
        chunked_response(*[b" " * 1024] * 6),
        id="several chunks",
    ),
    case(
        raw_response(padded_document(MAX_DOCUMENT_BYTES + 1), content_length=False),
        id="until close",
    ),
)
def test_fetch_refuses_a_body_over_the_limit(response):
    with raises(ClientMetadataError, match="too large") as caught:
        fetch(response)
    assert not caught.exception.transient


def test_fetch_accepts_a_chunked_body_under_the_limit():
    half = len(CLAUDE_BODY) // 2
    document, _ = fetch(chunked_response(CLAUDE_BODY[:half], CLAUDE_BODY[half:]))
    assert document == CLAUDE_DOCUMENT


# -- JSON --


@cases(
    case(b"{", "not valid JSON", id="truncated"),
    case(b"not json", "not valid JSON", id="text"),
    case(b'{"client_name": "\xff"}', "not valid JSON", id="invalid utf-8"),
    # Nested deeply enough to exhaust the parser's recursion limit, and
    # still under the size limit.
    case(b"[" * 5000, "not valid JSON", id="deeply nested arrays"),
    case(b'{"a":' * 1000, "not valid JSON", id="deeply nested objects"),
    case(b'{"a": ' + b"9" * 5000 + b"}", "not valid JSON", id="huge integer"),
    case(b"[]", "must be a JSON object", id="array"),
    case(b'"client"', "must be a JSON object", id="string"),
    case(b"null", "must be a JSON object", id="null"),
    case(b"42", "must be a JSON object", id="number"),
)
def test_fetch_refuses_a_body_that_is_not_a_json_object(body, reason):
    with raises(ClientMetadataError, match=reason) as caught:
        fetch(raw_response(body))
    assert not caught.exception.transient


def test_fetch_refuses_an_empty_body():
    with raises(ClientMetadataError, match="not valid JSON"):
        fetch(raw_response(b""))


def test_fetch_refuses_very_deep_json_by_size():
    # 100,000 brackets would exhaust the JSON parser's recursion limit. The
    # size limit stops the read first.
    with raises(ClientMetadataError, match="too large"):
        fetch(raw_response(b"[" * 100_000))


def test_fetch_never_raises_value_error_for_a_cache_control_header():
    head = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Cache-Control: max-age=\xb2\r\n"
        b"Content-Length: %d\r\n\r\n" % len(CLAUDE_BODY)
    )
    document, ttl = fetch([head, CLAUDE_BODY])
    assert document == CLAUDE_DOCUMENT
    assert ttl == cimd.DEFAULT_CACHE_SECONDS


# -- Network failures --


@cases(
    case([], id="connection closed"),
    case([b"this is not HTTP\r\n\r\n"], id="not HTTP"),
    case(
        raw_response(b"{", headers={"Content-Length": "100"}),
        id="body shorter than declared",
    ),
    case(
        raw_response(CLAUDE_BODY, headers={"Content-Length": "abc"}),
        id="invalid content-length",
    ),
)
def test_fetch_protocol_failure_is_transient(response):
    with raises(ClientMetadataError, match="Could not fetch") as caught:
        fetch(response)
    assert caught.exception.transient


def test_fetch_slow_response_is_cut_off_at_the_deadline():
    # Each read is quick enough to pass a per-read timeout, but 200 of them
    # would take 10 seconds. One deadline covers the whole fetch.
    head, body = raw_response(b" " * 199 + b"{}")
    drip = [head, *[body[i : i + 1] for i in range(len(body))]]
    backend = SlowBackend(drip, delay=0.05)

    with patch(cimd, "FETCH_DEADLINE_SECONDS", 0.5):
        started = time.monotonic()
        with raises(ClientMetadataError, match="Could not fetch") as caught:
            fetch(backend)
        elapsed = time.monotonic() - started

    assert 0.4 < elapsed < 2
    assert caught.exception.transient


def test_fetch_connect_falls_back_to_the_next_address():
    backend = RecordingBackend(raw_response(CLAUDE_BODY), refuse=["2606:4700::1111"])
    document, _ = fetch(backend, addresses=["2606:4700::1111", "93.184.216.34"])
    assert document == CLAUDE_DOCUMENT
    assert backend.attempts == [("2606:4700::1111", 443), ("93.184.216.34", 443)]


def test_fetch_fails_when_every_address_refuses_the_connection():
    addresses = ["2606:4700::1111", "93.184.216.34"]
    backend = RecordingBackend(raw_response(CLAUDE_BODY), refuse=addresses)
    with raises(ClientMetadataError, match="Could not fetch") as caught:
        fetch(backend, addresses=addresses)
    assert caught.exception.transient
    assert backend.attempts == [("2606:4700::1111", 443), ("93.184.216.34", 443)]


def test_fetch_connect_timeout_is_transient():
    backend = RecordingBackend(
        raw_response(CLAUDE_BODY),
        refuse=[RESOLVED_ADDRESS],
        refuse_with=httpcore.ConnectTimeout,
    )
    with raises(ClientMetadataError, match="Could not fetch") as caught:
        fetch(backend)
    assert caught.exception.transient


# -- DNS guard --


def test_fetch_checks_dns_before_connecting():
    backend = RecordingBackend(raw_response(CLAUDE_BODY))

    def refuse(*, host, port, timeout):
        raise ClientMetadataError("Could not fetch the client's metadata document")

    with (
        patch(cimd, "resolve_public_addresses", refuse),
        raises(ClientMetadataError, match="Could not fetch") as caught,
    ):
        fetch_metadata_document(CLAUDE_URL, network_backend=backend)
    assert backend.attempts == []
    # The resolver's own error reaches the caller, not a wrapped one.
    assert not caught.exception.transient


@cases(
    case(["10.0.0.5"], id="private"),
    case(["93.184.216.34", "169.254.169.254"], id="public and cloud metadata"),
    case(["::1"], id="loopback"),
)
def test_fetch_never_connects_to_a_host_with_a_non_public_address(answers):
    backend = RecordingBackend(raw_response(CLAUDE_BODY))
    infos = [(None, None, None, "", (address, 443)) for address in answers]

    # The real resolution check, with only the system lookup replaced.
    with (
        patch(cimd, "_getaddrinfo_within", lambda host, port, timeout: infos),
        raises(ClientMetadataError, match="Could not fetch") as caught,
    ):
        fetch_metadata_document(CLAUDE_URL, network_backend=backend)
    assert backend.attempts == []
    assert not caught.exception.transient


# -- Concurrency limit --


def test_fetch_fails_at_once_when_every_slot_is_taken():
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    backend = RecordingBackend(raw_response(CLAUDE_BODY))

    with patch(cimd, "_fetch_slots", slots):
        started = time.monotonic()
        with raises(ClientMetadataError, match="Could not fetch") as caught:
            fetch(backend)
        elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert caught.exception.transient
    assert backend.attempts == []


def test_fetch_releases_its_slot_after_success_and_failure():
    slots = threading.BoundedSemaphore(1)
    with patch(cimd, "_fetch_slots", slots):
        fetch(raw_response(CLAUDE_BODY))
        with raises(ClientMetadataError):
            fetch(raw_response(status="404 Not Found"))
        with raises(ClientMetadataError):
            fetch([])
        document, _ = fetch(raw_response(CLAUDE_BODY))
    assert document == CLAUDE_DOCUMENT
    # The one slot is free again.
    assert slots.acquire(blocking=False)


# -- The guarded backend and its deadline --


def test_guarded_backend_refuses_unix_sockets():
    backend = cimd._GuardedNetworkBackend(
        deadline=time.monotonic() + 5, inner=httpcore.MockBackend([])
    )
    with raises(httpcore.ConnectError):
        backend.connect_unix_socket("/var/run/docker.sock")


def test_guarded_backend_does_not_connect_after_the_deadline():
    inner = RecordingBackend([])
    backend = cimd._GuardedNetworkBackend(deadline=time.monotonic() - 1, inner=inner)
    with (
        patch(
            cimd, "resolve_public_addresses", lambda *, host, port, timeout: ["1.1.1.1"]
        ),
        raises(httpcore.ConnectTimeout),
    ):
        backend.connect_tcp("example.com", 443)
    assert inner.attempts == []


class TimeoutRecordingStream(httpcore.MockStream):
    def __init__(self, buffer: list[bytes]) -> None:
        super().__init__(buffer)
        self.read_timeouts: list[float | None] = []

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self.read_timeouts.append(timeout)
        return super().read(max_bytes, timeout)


def test_deadline_stream_caps_each_read_timeout_at_the_time_remaining():
    inner = TimeoutRecordingStream([b"a", b"b", b"c"])
    stream = cimd._DeadlineStream(inner, time.monotonic() + 2)

    stream.read(1024, timeout=60)
    stream.read(1024, timeout=None)
    stream.read(1024, timeout=0.25)

    longer, unset, shorter = inner.read_timeouts
    assert longer is not None and 0 < longer <= 2
    assert unset is not None and 0 < unset <= 2
    assert shorter == 0.25


def test_deadline_stream_times_out_once_the_deadline_has_passed():
    inner = TimeoutRecordingStream([b"a"])
    stream = cimd._DeadlineStream(inner, time.monotonic() - 1)

    with raises(httpcore.TimeoutException):
        stream.read(1024, timeout=60)
    with raises(httpcore.TimeoutException):
        stream.write(b"GET / HTTP/1.1\r\n", timeout=60)
    with raises(httpcore.TimeoutException):
        stream.start_tls(ssl.create_default_context(), "example.com", timeout=60)
    assert inner.read_timeouts == []


def test_deadline_stream_keeps_the_deadline_through_tls():
    inner = TimeoutRecordingStream([b"a"])
    stream = cimd._DeadlineStream(inner, time.monotonic() + 2)
    tls_stream = stream.start_tls(ssl.create_default_context(), "example.com")

    assert isinstance(tls_stream, cimd._DeadlineStream)
    tls_stream.read(1024, timeout=60)
    [timeout] = inner.read_timeouts
    assert timeout is not None and 0 < timeout <= 2
