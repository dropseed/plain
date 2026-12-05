import base64
import hashlib
import secrets
import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import urlparse, urlunparse

from plain.postgres import Field, types
from plain.utils import timezone

from plain import postgres

if TYPE_CHECKING:
    from datetime import datetime

    from app.users.models import User

__all__ = [
    "AccessToken",
    "AuthorizationCode",
    "OAuthApplication",
    "RefreshToken",
]

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Column sizes, also used to refuse oversized request values with a clear
# error before they reach the database.
MAX_REDIRECT_URIS_LENGTH = 2000
MAX_SCOPE_LENGTH = 500
MAX_RESOURCE_LENGTH = 2000
MAX_CODE_CHALLENGE_LENGTH = 128


def _generate_token() -> str:
    """A new opaque bearer token, handed to the client once and never stored."""
    return secrets.token_urlsafe(32)


def _hash_token(token: str) -> str:
    """What we persist for access/refresh tokens — a DB leak can't be replayed."""
    # utf-8 rather than ascii: a non-ASCII value from a client can't be a token
    # we issued, and should fail the lookup instead of raising.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# A client_name is self-asserted and shown on the consent screen, so it's kept
# short and stripped of control and formatting characters (including the
# bidirectional overrides that can make one name render as another).
MAX_CLIENT_NAME_LENGTH = 100


def _normalize_redirect_uri(uri: str) -> str:
    """Drop the port from loopback URIs so they match regardless of it (RFC 8252)."""
    parsed = urlparse(uri)
    if parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS:
        hostname = parsed.hostname or ""
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        return urlunparse(parsed._replace(netloc=netloc))
    return uri


def _is_allowed_redirect_uri(uri: str) -> bool:
    """OAuth 2.1: redirect URIs must be HTTPS, or loopback for native clients."""
    # Reject whitespace and fragments: redirect_uris are stored space-joined, so a
    # value containing whitespace would smuggle in a second, unvalidated URI.
    # Userinfo and backslashes are rejected because browsers and parsers disagree
    # about where the host ends when they're present.
    if (
        not uri.isascii()
        or not uri.isprintable()
        or "\\" in uri
        or any(c.isspace() for c in uri)
    ):
        return False
    try:
        parsed = urlparse(uri)
        hostname = parsed.hostname
        # Reading .port raises ValueError for a port that isn't a number in range.
        _ = parsed.port
    except ValueError:
        return False
    if not hostname or parsed.fragment or "@" in parsed.netloc:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and hostname in _LOOPBACK_HOSTS


def _validate_redirect_uris(redirect_uris: object) -> list[str]:
    """Return a client's own list of redirect URIs, or raise ValueError saying why not.

    Shared by dynamic registration and metadata documents, the two ways a
    client supplies its own redirect URIs.
    """
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or not all(isinstance(uri, str) for uri in redirect_uris)
    ):
        raise ValueError("redirect_uris must be a non-empty list of strings")
    if not all(_is_allowed_redirect_uri(uri) for uri in redirect_uris):
        raise ValueError("redirect_uris must be HTTPS or loopback")
    if len(" ".join(redirect_uris)) > MAX_REDIRECT_URIS_LENGTH:
        raise ValueError("redirect_uris are too long")
    return redirect_uris


def _clean_client_name(name: object) -> str:
    """A self-asserted client_name made safe to store and display."""
    if not isinstance(name, str):
        return ""
    visible = "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cf"))
    return " ".join(visible.split())[:MAX_CLIENT_NAME_LENGTH]


@postgres.register_model
class OAuthApplication(postgres.Model):
    """A registered OAuth client (Claude's connector, a CLI).

    Always a public client — proven by PKCE on the code exchange and by the
    refresh token on refresh, never a client secret.

    Registered clients get a random `client_id`. A client that presents a
    metadata document instead (see `cimd.py`) has its document URL as the
    `client_id`, and the `metadata_*` fields say when that document was
    fetched and how long it's trusted.
    """

    client_id: Field[str] = types.RandomStringField(length=32)
    name: Field[str] = types.TextField(max_length=255, default="", required=False)
    redirect_uris: Field[str] = types.TextField(max_length=MAX_REDIRECT_URIS_LENGTH)
    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    metadata_fetched_at: Field[datetime | None] = types.DateTimeField(
        allow_null=True, required=False, default=None
    )
    metadata_expires_at: Field[datetime | None] = types.DateTimeField(
        allow_null=True, required=False, default=None
    )

    model_options = postgres.Options(
        constraints=[
            postgres.UniqueConstraint(
                fields=["client_id"],
                name="plainoauthserver_oauthapplication_unique_client_id",
            ),
        ],
    )

    def __str__(self) -> str:
        return self.name

    def get_redirect_uris(self) -> list[str]:
        return self.redirect_uris.split()

    def is_loopback_only(self) -> bool:
        """Whether every redirect URI points at the user's own machine.

        MCP asks the consent screen to warn in that case: nothing about a
        metadata document or a dynamic registration proves *which* local
        program is asking.
        """
        return all(
            urlparse(uri).hostname in _LOOPBACK_HOSTS
            for uri in self.get_redirect_uris()
        )

    def is_valid_redirect_uri(self, uri: str) -> bool:
        registered = self.get_redirect_uris()
        if uri in registered:
            return True
        # Beyond an exact match, only a well-formed HTTPS or loopback URI can
        # match, and only by ignoring a loopback port. The check comes first
        # because normalizing rebuilds the authority from the parsed hostname:
        # "http://evil.com\@127.0.0.1/cb" would otherwise match a registered
        # "http://127.0.0.1/cb", and a browser sends that one to evil.com.
        if not _is_allowed_redirect_uri(uri):
            return False
        normalized = _normalize_redirect_uri(uri)
        return any(
            _normalize_redirect_uri(candidate) == normalized
            for candidate in registered
            if _is_allowed_redirect_uri(candidate)
        )


@postgres.register_model
class AuthorizationCode(postgres.Model):
    """Short-lived, single-use code from the authorization endpoint.

    Stored in plaintext: it's ephemeral, single-use, and bound by PKCE.
    """

    code: Field[str] = types.RandomStringField(length=48)
    application: Field[OAuthApplication] = types.ForeignKeyField(
        OAuthApplication, on_delete=postgres.CASCADE
    )
    user: Field[User] = types.ForeignKeyField("users.User", on_delete=postgres.CASCADE)
    redirect_uri: Field[str] = types.TextField(max_length=2000)
    scope: Field[str] = types.TextField(
        max_length=MAX_SCOPE_LENGTH, default="", required=False
    )
    resource: Field[str] = types.TextField(
        max_length=MAX_RESOURCE_LENGTH, default="", required=False
    )
    code_challenge: Field[str] = types.TextField(max_length=MAX_CODE_CHALLENGE_LENGTH)
    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    expires_at: Field[datetime] = types.DateTimeField()
    used: Field[bool] = types.BooleanField(default=False)

    model_options = postgres.Options(
        constraints=[
            # The code is the credential redeemed at the token endpoint, so
            # uniqueness is enforced by the DB rather than left to chance.
            postgres.UniqueConstraint(
                fields=["code"],
                name="plainoauthserver_authorizationcode_unique_code",
            ),
        ],
        indexes=[
            postgres.Index(
                name="plainoauthserver_authorizationcode_application_id_idx",
                fields=["application"],
            ),
            postgres.Index(
                name="plainoauthserver_authorizationcode_user_id_idx",
                fields=["user"],
            ),
        ],
    )

    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    def verify_code_challenge(self, code_verifier: str) -> bool:
        """Verify a PKCE code_verifier against the stored S256 challenge."""
        # utf-8 so a non-ASCII verifier fails the comparison instead of raising.
        digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return secrets.compare_digest(computed, self.code_challenge)


@postgres.register_model
class AccessToken(postgres.Model):
    """A bearer access token. Only its hash is stored."""

    token_hash: Field[str] = types.TextField(max_length=64)
    application: Field[OAuthApplication] = types.ForeignKeyField(
        OAuthApplication, on_delete=postgres.CASCADE
    )
    user: Field[User] = types.ForeignKeyField("users.User", on_delete=postgres.CASCADE)
    scope: Field[str] = types.TextField(
        max_length=MAX_SCOPE_LENGTH, default="", required=False
    )
    resource: Field[str] = types.TextField(
        max_length=MAX_RESOURCE_LENGTH, default="", required=False
    )
    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    expires_at: Field[datetime] = types.DateTimeField()
    revoked: Field[bool] = types.BooleanField(default=False)

    model_options = postgres.Options(
        constraints=[
            postgres.UniqueConstraint(
                fields=["token_hash"],
                name="plainoauthserver_accesstoken_unique_token_hash",
            ),
        ],
        indexes=[
            postgres.Index(
                name="plainoauthserver_accesstoken_user_id_idx", fields=["user"]
            ),
            postgres.Index(
                name="plainoauthserver_accesstoken_application_id_idx",
                fields=["application"],
            ),
        ],
    )

    def is_valid(self) -> bool:
        return not self.revoked and timezone.now() < self.expires_at

    @property
    def scopes(self) -> frozenset[str]:
        """The granted scope as a set — the shape a resource server checks against."""
        return frozenset(self.scope.split())


@postgres.register_model
class RefreshToken(postgres.Model):
    """A refresh token. Only its hash is stored; rotated on every use.

    Scope and resource live on the linked `access_token` — a refresh always
    has one (non-null CASCADE FK), so there's nothing to duplicate here.
    """

    token_hash: Field[str] = types.TextField(max_length=64)
    application: Field[OAuthApplication] = types.ForeignKeyField(
        OAuthApplication, on_delete=postgres.CASCADE
    )
    user: Field[User] = types.ForeignKeyField("users.User", on_delete=postgres.CASCADE)
    # CASCADE is load-bearing for the cleanup chore: it deletes access tokens
    # only when no live refresh token still points at them (see chores.py).
    access_token: Field[AccessToken] = types.ForeignKeyField(
        AccessToken, on_delete=postgres.CASCADE
    )
    created_at: Field[datetime] = types.DateTimeField(create_now=True)
    expires_at: Field[datetime] = types.DateTimeField()
    revoked: Field[bool] = types.BooleanField(default=False)

    model_options = postgres.Options(
        constraints=[
            postgres.UniqueConstraint(
                fields=["token_hash"],
                name="plainoauthserver_refreshtoken_unique_token_hash",
            ),
        ],
        indexes=[
            postgres.Index(
                name="plainoauthserver_refreshtoken_application_id_idx",
                fields=["application"],
            ),
            postgres.Index(
                name="plainoauthserver_refreshtoken_user_id_idx", fields=["user"]
            ),
            postgres.Index(
                name="plainoauthserver_refreshtoken_access_token_id_idx",
                fields=["access_token"],
            ),
        ],
    )

    def is_valid(self) -> bool:
        return not self.revoked and timezone.now() < self.expires_at
