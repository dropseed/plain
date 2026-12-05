"""OAuth 2.1 authorization server.

Implements the subset of OAuth 2.1 an MCP client (e.g. Claude's custom
connector) needs to authenticate an end user against a Plain app:

- Authorization server metadata (RFC 8414)
- Dynamic client registration (RFC 7591) — public clients, PKCE
- Client ID Metadata Documents (SEP-991) — URL client_ids, see cimd.py
- Authorization code grant with PKCE (RFC 7636), audience-bound (RFC 8707)
- Token endpoint with refresh-token rotation (RFC 6749, OAuth 2.1)
- Token revocation (RFC 7009)
"""

import string
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from plain.auth.views import AuthView
from plain.http import JsonResponse, Request, Response
from plain.postgres import transaction
from plain.runtime import settings
from plain.templates import Template
from plain.urls import reverse
from plain.utils import timezone
from plain.views import View

from .cimd import (
    ClientMetadataError,
    is_client_id_url,
    is_client_id_url_allowed,
    resolve_client_metadata,
)
from .models import (
    MAX_CODE_CHALLENGE_LENGTH,
    MAX_RESOURCE_LENGTH,
    MAX_SCOPE_LENGTH,
    AccessToken,
    AuthorizationCode,
    OAuthApplication,
    RefreshToken,
    _clean_client_name,
    _generate_token,
    _hash_token,
    _validate_redirect_uris,
)

_GRANT_TYPES = ["authorization_code", "refresh_token"]
_PKCE_CHARACTERS = frozenset(string.ascii_letters + string.digits + "-._~")
_RESPONSE_TYPES = ["code"]


def _issuer(request: Request) -> str:
    # request.scheme is proxy-aware (X-Forwarded-Proto), matching build_absolute_uri.
    return f"{request.scheme}://{request.host}"


class AuthorizationServerMetadataView(View):
    """RFC 8414 — served at /.well-known/oauth-authorization-server."""

    def get(self) -> JsonResponse:
        issuer = _issuer(self.request)
        metadata: dict[str, Any] = {
            "issuer": issuer,
            "authorization_endpoint": issuer + reverse("oauthserver:authorize"),
            "token_endpoint": issuer + reverse("oauthserver:token"),
            "revocation_endpoint": issuer + reverse("oauthserver:revoke"),
            "response_types_supported": _RESPONSE_TYPES,
            "grant_types_supported": _GRANT_TYPES,
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(settings.OAUTH_SERVER_SCOPES_SUPPORTED),
            # RFC 9207: every authorization response, success or error, carries
            # `iss`, so clients can tell which server answered.
            "authorization_response_iss_parameter_supported": True,
        }
        if settings.OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION:
            metadata["registration_endpoint"] = issuer + reverse("oauthserver:register")
        # Claude picks CIMD over DCR only when this is true *and* "none" is in
        # token_endpoint_auth_methods_supported (it always is — see above).
        if settings.OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS:
            metadata["client_id_metadata_document_supported"] = True
        return JsonResponse(metadata)


class RegisterView(View):
    """RFC 7591 — dynamic client registration.

    Open registration: a freshly registered client can do nothing until a real
    user completes the authorization + consent flow, so the risk is bounded.
    """

    def post(self) -> JsonResponse:
        if not settings.OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION:
            return _oauth_error(
                "invalid_request", "Dynamic registration is disabled", status_code=403
            )

        metadata = self.request.json_data
        if not isinstance(metadata, dict):
            return _oauth_error("invalid_client_metadata", "Body must be a JSON object")

        try:
            redirect_uris = _validate_redirect_uris(metadata.get("redirect_uris"))
        except ValueError as exc:
            return _oauth_error("invalid_redirect_uri", str(exc))

        # Every client is public (PKCE-proven); we never issue a secret, so any
        # requested token_endpoint_auth_method is overridden to "none".
        application = OAuthApplication(
            name=_clean_client_name(metadata.get("client_name")),
            redirect_uris=" ".join(redirect_uris),
        )
        application.create()

        return JsonResponse(
            {
                "client_id": application.client_id,
                "client_id_issued_at": int(application.created_at.timestamp()),
                "redirect_uris": redirect_uris,
                "token_endpoint_auth_method": "none",
                "grant_types": _GRANT_TYPES,
                "response_types": _RESPONSE_TYPES,
                "client_name": application.name,
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )


class AuthorizeView(AuthView):
    """Authorization endpoint. GET shows consent; POST records the decision."""

    login_required = True

    def get(self) -> Response:
        application, error = self._validate_request(self.request.query_params)
        if error:
            return self._render({"error": error})

        assert application is not None  # a None error implies a valid client
        params = self.request.query_params
        client_id = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        return self._render(
            {
                "application": application,
                # A client_name is self-asserted, so for a metadata-document
                # client the consent screen leads with the host that serves
                # the document — the one thing about the client we've verified.
                "client_host": (
                    urlparse(client_id).hostname
                    if is_client_id_url(client_id)
                    else None
                ),
                "redirect_host": urlparse(redirect_uri).hostname or "",
                "loopback_only": application.is_loopback_only(),
                "scope": params.get("scope", ""),
                "params": {
                    "response_type": "code",
                    "client_id": params.get("client_id", ""),
                    "redirect_uri": params.get("redirect_uri", ""),
                    "scope": params.get("scope", ""),
                    "state": params.get("state", ""),
                    "resource": params.get("resource", ""),
                    "code_challenge": params.get("code_challenge", ""),
                    "code_challenge_method": params.get("code_challenge_method")
                    or "S256",
                },
            }
        )

    def post(self) -> Response:
        form = self.request.form_data
        application, error = self._validate_request(form)
        if error:
            return JsonResponse(
                {"error": "invalid_request", "error_description": error},
                status_code=400,
            )
        assert application is not None  # a None error implies a valid client

        # redirect_uri was validated against the client by _validate_request,
        # so it's safe to redirect back to.
        redirect_uri = form.get("redirect_uri", "")
        state = form.get("state", "")

        if form.get("action") != "approve":
            return self._redirect_to_client(
                redirect_uri,
                {
                    "error": "access_denied",
                    "state": state,
                    "iss": _issuer(self.request),
                },
            )

        # login_required=True guarantees a user, but the checker can't see that
        # from the class attribute -- AuthView.user stays `User | None`.
        assert self.user is not None

        auth_code = AuthorizationCode(
            application=application,
            user=self.user,
            redirect_uri=redirect_uri,
            scope=form.get("scope", ""),
            resource=form.get("resource", ""),
            code_challenge=form.get("code_challenge", ""),
            expires_at=timezone.now()
            + timedelta(seconds=settings.OAUTH_SERVER_CODE_EXPIRY),
        )
        auth_code.create()

        return self._redirect_to_client(
            redirect_uri,
            {"code": auth_code.code, "state": state, "iss": _issuer(self.request)},
        )

    def _redirect_to_client(
        self, redirect_uri: str, params: dict[str, str]
    ) -> Response:
        """Send the browser back to the client with the authorization response.

        This is a page that navigates itself, not a 302. The consent form posts
        here, and browsers apply CSP `form-action` to every redirect that
        follows a form submission — so under the common `form-action 'self'`
        a 302 to the client is blocked and Approve silently does nothing. A
        navigation started by the page isn't a form submission, so it works
        under any policy.
        """
        location = _with_query(redirect_uri, params)
        html = Template("oauthserver/redirect.html").render({"location": location})
        # The location carries the authorization code.
        return Response(
            html,
            content_type="text/html",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    def _render(self, context: dict[str, Any]) -> Response:
        # Always supply every variable the template reads (Jinja runs in strict
        # mode), so the template needs no `is defined` guards.
        full = {
            "request": self.request,
            "error": None,
            "application": None,
            "client_host": None,
            "redirect_host": "",
            "loopback_only": False,
            "scope": "",
            "params": {},
            **context,
        }
        html = Template("oauthserver/authorize.html").render(full)
        return Response(html, content_type="text/html")

    def _validate_request(
        self, params: Any
    ) -> tuple[OAuthApplication | None, str | None]:
        """Validate an authorization request. Returns (application, error).

        Stops at the first problem. `application` is set once the client
        resolves, so a redirect-back is only ever attempted against a URI
        already proven to belong to that client.
        """
        if _contains_nul(params):
            return None, "Request values must not contain NUL characters"
        if params.get("response_type", "") != "code":
            return None, "response_type must be 'code'"

        client_id = params.get("client_id", "")
        if not client_id:
            return None, "Missing client_id"
        if is_client_id_url(client_id):
            # A URL client_id names a hosted metadata document — fetched (or
            # served from the stored copy) and registered on the fly.
            if not is_client_id_url_allowed(client_id):
                return None, f"Unknown client_id: {client_id}"
            if _is_this_server(client_id, self.request.host):
                # Never fetch from ourselves (draft -03 §6).
                return None, "client_id must not be on this server"
            try:
                application = resolve_client_metadata(client_id)
            except ClientMetadataError as e:
                return None, f"Could not use client_id {client_id}: {e}"
        else:
            try:
                application = OAuthApplication.query.get(
                    OAuthApplication.client_id.equals(client_id)
                )
            except OAuthApplication.DoesNotExist:
                return None, f"Unknown client_id: {client_id}"

        # Validate the redirect target before anything else can act on it —
        # OAuth 2.1 §4.1.2.1 says to inform the user here, not redirect.
        if not application.is_valid_redirect_uri(params.get("redirect_uri", "")):
            return application, "Invalid redirect_uri"

        code_challenge = params.get("code_challenge", "")
        if not code_challenge:
            return application, "Missing code_challenge (PKCE is required)"
        # RFC 7636 §4.2: an S256 challenge is 43 base64url characters; the
        # grammar allows up to 128.
        max_length = MAX_CODE_CHALLENGE_LENGTH
        if not 43 <= len(
            code_challenge
        ) <= max_length or not _PKCE_CHARACTERS.issuperset(code_challenge):
            return application, "Invalid code_challenge"
        method = params.get("code_challenge_method", "")
        if method and method != "S256":
            return application, "code_challenge_method must be 'S256'"

        # Don't grant scopes the app never advertised — a consumer gating tools
        # on scopes would otherwise treat an unconfigured scope as granted.
        supported = set(settings.OAUTH_SERVER_SCOPES_SUPPORTED)
        unsupported = [s for s in params.get("scope", "").split() if s not in supported]
        if unsupported:
            return application, f"Unsupported scope(s): {' '.join(unsupported)}"
        if len(params.get("scope", "")) > MAX_SCOPE_LENGTH:
            return application, "scope is too long"

        # Every token is bound to one resource, and validate_access_token
        # requires a match, so a token without one would never work.
        resource = params.get("resource", "")
        if not resource:
            return application, "Missing resource (RFC 8707 resource indicator)"
        if not _is_valid_resource(resource):
            return application, "Invalid resource"

        return application, None


class TokenView(View):
    """Token endpoint — authorization_code and refresh_token grants."""

    def post(self) -> JsonResponse:
        grant_type = self.request.form_data.get("grant_type", "")
        match grant_type:
            case "authorization_code":
                return self._authorization_code()
            case "refresh_token":
                return self._refresh_token()
            case _:
                return _oauth_error(
                    "unsupported_grant_type", f"Unsupported grant_type: {grant_type!r}"
                )

    def _authorization_code(self) -> JsonResponse:
        application = _resolve_client(self.request, for_new_tokens=True)
        if isinstance(application, JsonResponse):
            return application

        form = self.request.form_data
        code_value = form.get("code", "")
        code_verifier = form.get("code_verifier", "")
        if not code_value:
            return _oauth_error("invalid_request", "Missing code")
        if not code_verifier:
            return _oauth_error(
                "invalid_request", "Missing code_verifier (PKCE required)"
            )

        # Lock the code row so two concurrent exchanges can't both spend it.
        with transaction.atomic():
            try:
                # Condition order mirrors the `filter(**kwargs)` this replaced:
                # it sorted its kwargs, typed conditions keep the order written.
                auth_code = AuthorizationCode.query.for_update().get(
                    AuthorizationCode.application.id.equals(application.id),
                    AuthorizationCode.code.equals(code_value),
                )
            except AuthorizationCode.DoesNotExist:
                return _oauth_error("invalid_grant", "Invalid authorization code")

            if auth_code.used:
                return _oauth_error("invalid_grant", "Authorization code already used")
            if auth_code.is_expired():
                return _oauth_error("invalid_grant", "Authorization code expired")
            if auth_code.redirect_uri != form.get("redirect_uri", ""):
                return _oauth_error("invalid_grant", "redirect_uri mismatch")
            if _requests_other_resource(form, auth_code.resource):
                return _resource_mismatch_error()
            if not auth_code.verify_code_challenge(code_verifier):
                return _oauth_error("invalid_grant", "PKCE verification failed")

            auth_code.used = True
            auth_code.update(fields=["used"])

            return _issue_tokens(
                application, auth_code.user, auth_code.scope, auth_code.resource
            )

    def _refresh_token(self) -> JsonResponse:
        application = _resolve_client(self.request, for_new_tokens=True)
        if isinstance(application, JsonResponse):
            return application

        token_value = self.request.form_data.get("refresh_token", "")
        if not token_value:
            return _oauth_error("invalid_request", "Missing refresh_token")

        # Lock the row so concurrent reuse of one refresh token can't fork into
        # two valid token pairs — the second waits, then sees it revoked.
        with transaction.atomic():
            try:
                refresh = (
                    RefreshToken.query.for_update()
                    .join("access_token")
                    .get(
                        RefreshToken.application.id.equals(application.id),
                        RefreshToken.token_hash.equals(_hash_token(token_value)),
                    )
                )
            except RefreshToken.DoesNotExist:
                return _oauth_error("invalid_grant", "Invalid refresh token")

            if not refresh.is_valid():
                return _oauth_error("invalid_grant", "Refresh token is no longer valid")

            # Carry the grant forward from the old access token before revoking it.
            scope = refresh.access_token.scope
            resource = refresh.access_token.resource
            if not resource:
                # Granted before every token had to name its resource. Its
                # tokens can't pass validate_access_token, so send the client
                # back through authorization instead of issuing more of them.
                return _oauth_error(
                    "invalid_grant", "Grant has no resource; authorize again"
                )
            if _requests_other_resource(self.request.form_data, resource):
                return _resource_mismatch_error()

            # Rotate: invalidate the old pair before issuing a new one.
            refresh.revoked = True
            refresh.update(fields=["revoked"])
            refresh.access_token.revoked = True
            refresh.access_token.update(fields=["revoked"])

            return _issue_tokens(application, refresh.user, scope, resource)


class RevocationView(View):
    """RFC 7009 — always responds 200, even for unknown tokens."""

    def post(self) -> Response:
        application = _resolve_client(self.request)
        if isinstance(application, JsonResponse):
            return application

        token_value = self.request.form_data.get("token", "")
        if not token_value:
            return Response(status_code=200)
        token_hash = _hash_token(token_value)

        revoked = AccessToken.query.where(
            AccessToken.application.id.equals(application.id),
            AccessToken.token_hash.equals(token_hash),
        ).update(revoked=True)
        if revoked:
            return Response(status_code=200)

        try:
            refresh = RefreshToken.query.get(
                RefreshToken.application.id.equals(application.id),
                RefreshToken.token_hash.equals(token_hash),
            )
        except RefreshToken.DoesNotExist:
            return Response(status_code=200)

        refresh.revoked = True
        refresh.update(fields=["revoked"])
        AccessToken.query.where(AccessToken.id.equals(refresh.access_token.id)).update(
            revoked=True
        )
        return Response(status_code=200)


def _requests_other_resource(form: Any, granted_resource: str) -> bool:
    """Whether a token request names a resource other than the one granted.

    RFC 8707 lets a token request repeat `resource`. Each grant covers one
    resource, so the only acceptable value is that one.
    """
    requested = form.getlist("resource")
    return any(value != granted_resource for value in requested)


def _resource_mismatch_error() -> JsonResponse:
    return _oauth_error(
        "invalid_target", "resource does not match the authorized resource"
    )


def _is_valid_resource(resource: str) -> bool:
    """RFC 8707 §2: an absolute URI with no fragment. Limited to http(s)."""
    if (
        len(resource) > MAX_RESOURCE_LENGTH
        or not resource.isascii()
        or not resource.isprintable()
    ):
        return False
    if any(c.isspace() for c in resource):
        return False
    try:
        parsed = urlparse(resource)
    except ValueError:
        return False
    return (
        parsed.scheme in ("https", "http")
        and bool(parsed.netloc)
        and not parsed.fragment
    )


def _contains_nul(params: Any) -> bool:
    """Whether any key or value has a NUL, which Postgres text can't store."""
    return any(
        "\x00" in key or any("\x00" in value for value in values)
        for key, values in params.lists()
    )


def _is_this_server(client_id: str, request_host: str) -> bool:
    """Whether a client_id URL points at this server, however the host is written."""
    try:
        client = urlparse(client_id)
        server = urlparse(f"//{request_host}")
        client_port = client.port or 443
        server_port = server.port or 443
    except ValueError:
        # validate_client_id_url rejects a malformed URL with a clear message.
        return False
    client_host = (client.hostname or "").rstrip(".")
    server_host = (server.hostname or "").rstrip(".")
    return client_host == server_host and client_port == server_port


def _resolve_client(
    request: Request, *, for_new_tokens: bool = False
) -> OAuthApplication | JsonResponse:
    """Look up the public client by client_id (PKCE / the refresh token is the proof).

    A metadata-document client is looked up the same way — its row was created
    at /authorize, and nothing here depends on the document (the redirect_uri
    is bound to the code, not re-checked against the registration), so the
    token and revocation endpoints never fetch. When tokens are about to be
    issued, the settings still have to allow that client — turning metadata
    documents off stops refreshes too. Revocation is always allowed.
    """
    # Every value on these endpoints is checked here because both call this
    # first: a NUL would otherwise reach a Postgres query and raise.
    if _contains_nul(request.form_data):
        return _oauth_error(
            "invalid_request", "Request values must not contain NUL characters"
        )
    client_id = request.form_data.get("client_id", "")
    if not client_id:
        return _oauth_error("invalid_client", "Missing client_id", status_code=401)

    try:
        application = OAuthApplication.query.get(
            OAuthApplication.client_id.equals(client_id)
        )
    except OAuthApplication.DoesNotExist:
        return _oauth_error("invalid_client", "Unknown client", status_code=401)

    if for_new_tokens and is_client_id_url(client_id):
        if not is_client_id_url_allowed(client_id):
            return _oauth_error("invalid_client", "Unknown client", status_code=401)
        if application.metadata_fetched_at is None:
            # The client's document went missing or became invalid at its
            # last fetch. It gets tokens again once a fetch succeeds.
            return _oauth_error(
                "invalid_client", "Client metadata is no longer valid", status_code=401
            )
    return application


def _issue_tokens(
    application: OAuthApplication, user: Any, scope: str, resource: str
) -> JsonResponse:
    # Both callers run inside the transaction that locked the code/refresh row,
    # so these two inserts are already atomic with the rotation.
    access_value = _generate_token()
    refresh_value = _generate_token()
    now = timezone.now()

    access_token = AccessToken(
        application=application,
        user=user,
        scope=scope,
        resource=resource,
        token_hash=_hash_token(access_value),
        expires_at=now + timedelta(seconds=settings.OAUTH_SERVER_ACCESS_TOKEN_EXPIRY),
    )
    access_token.create()
    refresh_token = RefreshToken(
        application=application,
        user=user,
        access_token=access_token,
        token_hash=_hash_token(refresh_value),
        expires_at=now + timedelta(seconds=settings.OAUTH_SERVER_REFRESH_TOKEN_EXPIRY),
    )
    refresh_token.create()

    return JsonResponse(
        {
            "access_token": access_value,
            "token_type": "Bearer",
            "expires_in": settings.OAUTH_SERVER_ACCESS_TOKEN_EXPIRY,
            "refresh_token": refresh_value,
            "scope": scope,
        },
        headers={"Cache-Control": "no-store"},
    )


def _with_query(redirect_uri: str, params: dict[str, str]) -> str:
    """`redirect_uri` with the non-empty `params` added to its query string."""
    params = {k: v for k, v in params.items() if v}
    parsed = urlparse(redirect_uri)
    separator = "&" if parsed.query else ""
    new_query = parsed.query + separator + urlencode(params)
    return urlunparse(parsed._replace(query=new_query))


def _oauth_error(
    error: str, description: str, *, status_code: int = 400
) -> JsonResponse:
    """An RFC 6749 error response (`{"error", "error_description"}`)."""
    return JsonResponse(
        {"error": error, "error_description": description}, status_code=status_code
    )
