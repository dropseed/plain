"""Contract tests for the OAuth 2.1 authorization server endpoints."""

from datetime import timedelta

from oauth_helpers import (
    REDIRECT_URI,
    RESOURCE,
    authorization_response_location,
    authorization_response_params,
    generate_pkce_pair,
    issue_token_pair,
    login_as,
    make_auth_code,
    make_public_app,
    make_user,
    meta_refresh_location,
)
from plain.oauthserver.models import (
    AccessToken,
    AuthorizationCode,
    OAuthApplication,
    RefreshToken,
)
from plain.testing import Client, case, cases, override_settings
from plain.utils import timezone

# -- Authorization server metadata (RFC 8414) --


def test_metadata_spec_exact_path_with_trailing_slash_setting():
    """RFC 8414 clients construct /.well-known/oauth-authorization-server
    exactly (no trailing slash) and may not follow redirects — the metadata
    must serve 200 there even when URLS_TRAILING_SLASH=True.
    """
    with override_settings(URLS_TRAILING_SLASH=True):
        response = Client().get("/.well-known/oauth-authorization-server")
        assert response.status_code == 200
        assert response.json_data["issuer"]


def test_metadata_document():
    data = Client().get("/.well-known/oauth-authorization-server").json_data
    assert data["response_types_supported"] == ["code"]
    assert "authorization_code" in data["grant_types_supported"]
    assert "refresh_token" in data["grant_types_supported"]
    assert data["code_challenge_methods_supported"] == ["S256"]
    # Public clients + DCR are what Claude needs.
    assert "none" in data["token_endpoint_auth_methods_supported"]
    assert "registration_endpoint" in data
    assert "offline_access" in data["scopes_supported"]
    # RFC 9207: every authorization response carries `iss`.
    assert data["authorization_response_iss_parameter_supported"] is True


# -- Dynamic client registration (RFC 7591) --


def test_register_public_client():
    response = Client().post(
        "/oauth/register",
        json_data={
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201
    data = response.json_data
    assert data["client_id"]
    assert "client_secret" not in data  # always a public client
    assert data["token_endpoint_auth_method"] == "none"
    assert OAuthApplication.query.filter(client_id=data["client_id"]).exists()


def test_register_overrides_requested_auth_method_to_public():
    # We only issue public clients, so a request for a secret-based method
    # still yields a public client with no secret.
    response = Client().post(
        "/oauth/register",
        json_data={
            "redirect_uris": ["https://app.example.com/callback"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert response.status_code == 201
    data = response.json_data
    assert data["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in data


def test_register_rejects_missing_redirect_uris():
    response = Client().post(
        "/oauth/register",
        json_data={"client_name": "x"},
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"


def test_register_rejects_non_https_redirect():
    response = Client().post(
        "/oauth/register",
        json_data={"redirect_uris": ["http://evil.example.com/cb"]},
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"


def test_register_rejects_whitespace_smuggled_redirect():
    # A value with internal whitespace would split into a second, unvalidated
    # URI once stored space-joined.
    response = Client().post(
        "/oauth/register",
        json_data={
            "redirect_uris": ["https://ok.example.com/cb http://evil.example.com/cb"]
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"


@cases(
    case("https://ex\u00e4mple.com/cb", id="non-ASCII host"),
    case("https://example.com/cb\u00e9", id="non-ASCII path"),
    case("https://example.com\\@evil.example.com/cb", id="backslash"),
    case("https://example.com/a\\b", id="backslash in path"),
    case("https://user@example.com/cb", id="userinfo"),
    case("https://user:pw@example.com/cb", id="userinfo with password"),
    case("https://[x]/cb", id="malformed bracketed host"),
    case("https://example.com]/cb", id="unmatched bracket"),
    case("https:///cb", id="missing host"),
    case("https://", id="scheme only"),
    case("https://example.com/cb#fragment", id="fragment"),
    case("https://example.com/cb\tx", id="tab"),
    case("com.example.app:/cb", id="custom scheme"),
    case("javascript:alert(1)", id="javascript"),
    case("", id="empty"),
)
def test_register_rejects_unsafe_redirect_uri(redirect_uri):
    # Browsers and URL parsers disagree about where the host ends in several
    # of these, so the URI shown at consent might not be where the code goes.
    response = Client().post(
        "/oauth/register",
        json_data={"redirect_uris": ["https://ok.example.com/cb", redirect_uri]},
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"
    assert not OAuthApplication.query.exists()


@cases(
    case(["https://example.com/cb", 5], id="number"),
    case(["https://example.com/cb", None], id="null"),
    case([["https://example.com/cb"]], id="nested list"),
    case("https://example.com/cb", id="string"),
    case({"0": "https://example.com/cb"}, id="object"),
    case([], id="empty list"),
)
def test_register_rejects_redirect_uris_that_are_not_a_list_of_strings(redirect_uris):
    response = Client().post(
        "/oauth/register", json_data={"redirect_uris": redirect_uris}
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"


def test_register_rejects_redirect_uris_that_are_too_long_together():
    # Each URI is valid. Joined, they are longer than the 2,000 characters
    # a registration stores.
    redirect_uris = [f"https://example.com/{'x' * 480}/{n}" for n in range(5)]
    response = Client().post(
        "/oauth/register", json_data={"redirect_uris": redirect_uris}
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"
    assert not OAuthApplication.query.exists()


@cases(
    case("https://example.com/cb\x00", id="NUL"),
    case("https://example.com/cb\x01", id="control character"),
    case("https://example.com/cb\x7f", id="DEL"),
)
def test_register_rejects_control_characters_in_redirect_uri(redirect_uri):
    response = Client().post(
        "/oauth/register", json_data={"redirect_uris": [redirect_uri]}
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_redirect_uri"


@cases(
    case("Claude", "Claude", id="unchanged"),
    case("  My \t\n  App  ", "My App", id="whitespace collapsed"),
    case("Claude\u202e", "Claude", id="bidi override removed"),
    case("Cla\u200bude", "Claude", id="zero-width space removed"),
    case("Claude\x00\x07", "Claude", id="control characters removed"),
    case("x" * 300, "x" * 100, id="truncated to 100"),
    case(None, "", id="null"),
    case(42, "", id="number"),
    case(["Claude"], "", id="list"),
    case({"en": "Claude"}, "", id="object"),
)
def test_register_cleans_client_name(client_name, expected):
    response = Client().post(
        "/oauth/register",
        json_data={
            "redirect_uris": ["https://app.example.com/callback"],
            "client_name": client_name,
        },
    )
    assert response.status_code == 201
    # The response reports the name as stored, not as sent.
    assert response.json_data["client_name"] == expected
    application = OAuthApplication.query.get(client_id=response.json_data["client_id"])
    assert application.name == expected


def test_register_without_client_name():
    response = Client().post(
        "/oauth/register",
        json_data={"redirect_uris": ["https://app.example.com/callback"]},
    )
    assert response.status_code == 201
    assert response.json_data["client_name"] == ""


# Registration disabled
#
# OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION = False locks down DCR.
def test_registration_disabled_register_returns_403():
    with override_settings(OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION=False):
        response = Client().post(
            "/oauth/register",
            json_data={"redirect_uris": ["https://app.example.com/cb"]},
        )
        assert response.status_code == 403


def test_registration_disabled_metadata_omits_registration_endpoint():
    with override_settings(OAUTH_SERVER_ALLOW_DYNAMIC_REGISTRATION=False):
        data = Client().get("/.well-known/oauth-authorization-server").json_data
        assert "registration_endpoint" not in data


# -- Authorization endpoint --


def test_authorize_requires_login():
    public_app = make_public_app()
    _, challenge = generate_pkce_pair()
    response = Client().get(
        "/oauth/authorize",
        query_params={
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 302


def test_authorize_consent_page_renders():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.get(
        "/oauth/authorize",
        query_params={
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 200
    body = response.text
    assert "Test App" in body
    assert "Approve" in body
    assert "Deny" in body


def test_authorize_missing_pkce_shows_error():
    public_app = make_public_app()
    client = login_as(make_user())
    response = client.get(
        "/oauth/authorize",
        query_params={
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
        },
    )
    assert response.status_code == 200
    assert "code_challenge" in response.text


def test_authorize_approve_returns_page_that_navigates_to_the_client():
    # Not a 302: under a `form-action 'self'` CSP a browser blocks a redirect
    # that follows the consent form's POST, so the page navigates itself.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": "read",
            "state": "xyz123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/html")
    assert "Location" not in response.headers
    # The page's URL carries the authorization code.
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Referrer-Policy"] == "no-referrer"

    location = authorization_response_location(response)
    assert location.startswith(REDIRECT_URI + "?")
    assert meta_refresh_location(response) == location

    auth_code = AuthorizationCode.query.get(application=public_app)
    assert authorization_response_params(response) == {
        "code": auth_code.code,
        "state": "xyz123",
        "iss": "https://testserver",  # RFC 9207
    }


def test_authorize_deny_returns_page_with_access_denied_and_iss():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "deny",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "state": "xyz123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Referrer-Policy"] == "no-referrer"

    location = authorization_response_location(response)
    assert location.startswith(REDIRECT_URI + "?")
    assert meta_refresh_location(response) == location
    # state survives a denial, and a denial carries `iss` too.
    assert authorization_response_params(response) == {
        "error": "access_denied",
        "state": "xyz123",
        "iss": "https://testserver",
    }
    assert not AuthorizationCode.query.exists()


def test_authorize_without_an_action_is_a_denial():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
        },
    )
    # No state was sent, so none is returned.
    assert authorization_response_params(response) == {
        "error": "access_denied",
        "iss": "https://testserver",
    }
    assert not AuthorizationCode.query.exists()


def test_authorize_response_keeps_the_redirect_uri_query_and_encodes_state():
    redirect_uri = "https://app.example.com/callback?tenant=acme&next=%2Fhome"
    application = OAuthApplication.query.create(name="App", redirect_uris=redirect_uri)
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    state = "a b&c=d'\"<>#%\u00e9"
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": application.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
        },
    )
    location = authorization_response_location(response)
    assert location.startswith(redirect_uri + "&code=")
    assert meta_refresh_location(response) == location
    params = authorization_response_params(response)
    assert params["tenant"] == "acme"
    assert params["next"] == "/home"
    assert params["state"] == state
    # Nothing in the state reaches the page unescaped.
    assert state not in response.text
    assert "<>" not in response.text


def test_authorize_response_iss_follows_the_request_host():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "https://auth.example.com/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
        },
    )
    assert authorization_response_params(response)["iss"] == "https://auth.example.com"
    metadata = Client().get(
        "https://auth.example.com/.well-known/oauth-authorization-server"
    )
    assert metadata.json_data["issuer"] == "https://auth.example.com"


def test_authorize_response_navigates_to_a_redirect_uri_containing_a_quote():
    redirect_uri = "https://app.example.com/o'brien/callback"
    application = OAuthApplication.query.create(name="App", redirect_uris=redirect_uri)
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": application.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
        },
    )
    location = authorization_response_location(response)
    assert location.startswith(redirect_uri + "?code=")
    assert meta_refresh_location(response) == location


def test_authorize_rejects_unsupported_scope():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": "read admin",  # "admin" is not in OAUTH_SERVER_SCOPES_SUPPORTED
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 400
    assert not AuthorizationCode.query.filter(application=public_app).exists()


def test_authorize_rejects_unregistered_redirect_uri():
    # The open-redirect / code-injection guard: an approve POST whose
    # redirect_uri isn't registered to the client must be refused outright,
    # never redirected to and never minting a code.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": "https://evil.example.com/cb",
            "scope": "read",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 400
    assert "Location" not in response.headers
    assert "evil.example.com" not in response.text
    assert not AuthorizationCode.query.filter(application=public_app).exists()


@cases(
    # A browser reads the backslash as a slash and goes to evil.example.com,
    # while a parser that doesn't sees the loopback host after the "@".
    case("http://evil.example.com\\@localhost/callback", id="backslash before @"),
    case("http://evil.example.com\\@localhost:3000/callback", id="backslash and port"),
    case("http://evil.example.com\\@127.0.0.1/callback", id="backslash before IP"),
    case("http://user@localhost:3000/callback", id="userinfo"),
    case("http://user:pw@localhost:3000/callback", id="userinfo with password"),
    case("http://localhost:3000/callback#fragment", id="fragment"),
    case("http://localhost:3000/callback?x=1", id="added query"),
    case("http://localhost:3000/other", id="other path"),
    case("https://localhost:3000/callback", id="https instead of http"),
    case("http://localhost.evil.example.com:3000/callback", id="loopback as a prefix"),
    case("http://[x]/cb", id="malformed bracketed host"),
    case("http://localhost]:3000/callback", id="unmatched bracket"),
    case("http://loc\u00e4lhost:3000/callback", id="non-ASCII"),
    case("https://claude.ai:443/api/mcp/auth_callback", id="default port on https"),
    case("https://CLAUDE.AI/api/mcp/auth_callback", id="https host in another case"),
    case("https://claude.ai/api/mcp/auth_callback/", id="trailing slash"),
    case("", id="empty"),
)
def test_authorize_rejects_redirect_uri_that_only_resembles_a_registered_one(
    redirect_uri,
):
    # Registered: https://claude.ai/api/mcp/auth_callback and
    # http://localhost:3000/callback. Only a loopback port may differ.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = {
        "response_type": "code",
        "resource": RESOURCE,
        "client_id": public_app.client_id,
        "redirect_uri": redirect_uri,
        "scope": "read",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }

    page = client.get("/oauth/authorize", query_params=params)
    approve = client.post("/oauth/authorize", form_data={**params, "action": "approve"})

    assert page.status_code == 200
    assert "Invalid redirect_uri" in page.text
    assert "<form" not in page.text
    assert approve.status_code == 400
    assert approve.json_data["error_description"] == "Invalid redirect_uri"
    assert not AuthorizationCode.query.exists()


@cases(
    "http://localhost:3000/callback",
    "http://localhost:51234/callback",
    "http://localhost/callback",
)
def test_authorize_accepts_registered_loopback_redirect_uri_on_any_port(redirect_uri):
    # RFC 8252: a native client picks its loopback port at run time.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
        },
    )
    assert response.status_code == 200
    assert authorization_response_location(response).startswith(redirect_uri + "?code=")


def test_authorize_accepts_a_preregistered_custom_scheme_redirect_uri():
    # Dynamic registration refuses custom schemes, but an application created
    # in the app's own code may have one. It matches exactly or not at all.
    application = OAuthApplication.query.create(
        name="Mobile App", redirect_uris="com.example.app:/oauth/callback"
    )
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = {
        "action": "approve",
        "response_type": "code",
        "resource": RESOURCE,
        "client_id": application.client_id,
        "code_challenge": challenge,
    }

    exact = client.post(
        "/oauth/authorize",
        form_data={**params, "redirect_uri": "com.example.app:/oauth/callback"},
    )
    other = client.post(
        "/oauth/authorize",
        form_data={**params, "redirect_uri": "com.example.app:/oauth/other"},
    )

    assert exact.status_code == 200
    assert authorization_response_location(exact).startswith(
        "com.example.app:/oauth/callback?code="
    )
    assert other.status_code == 400


@cases(
    case("a" * 42, id="42 characters"),
    case("a" * 129, id="129 characters"),
    case("a" * 5000, id="5000 characters"),
    case("a" * 42 + "+", id="plus"),
    case("a" * 42 + "/", id="slash"),
    case("a" * 42 + "=", id="padding"),
    case("a" * 42 + " ", id="space"),
    case("a" * 42 + "\u00e9", id="non-ASCII"),
)
def test_authorize_rejects_invalid_code_challenge(code_challenge):
    public_app = make_public_app()
    client = login_as(make_user())
    params = {
        "response_type": "code",
        "resource": RESOURCE,
        "client_id": public_app.client_id,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }

    page = client.get("/oauth/authorize", query_params=params)
    approve = client.post("/oauth/authorize", form_data={**params, "action": "approve"})

    assert page.status_code == 200
    assert "Invalid code_challenge" in page.text
    assert "<form" not in page.text
    assert approve.status_code == 400
    assert approve.json_data["error_description"] == "Invalid code_challenge"
    assert not AuthorizationCode.query.exists()


@cases(
    case("a" * 43, id="43 characters"),
    case("a" * 128, id="128 characters"),
    case("AZaz09-._~" + "a" * 33, id="every allowed character"),
)
def test_authorize_accepts_code_challenge_within_the_rfc_7636_grammar(code_challenge):
    public_app = make_public_app()
    client = login_as(make_user())
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": code_challenge,
        },
    )
    assert response.status_code == 200
    assert "code" in authorization_response_params(response)


def test_authorize_rejects_code_challenge_method_other_than_s256():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "plain",
        },
    )
    assert response.status_code == 400
    assert not AuthorizationCode.query.exists()


@cases(
    case({"resource": "https://mcp.example.com/" + "x" * 2000}, id="resource"),
    case({"scope": " ".join(["read"] * 200)}, id="repeated scope"),
)
def test_authorize_rejects_resource_or_scope_too_long_to_store(extra):
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    response = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            **extra,
        },
    )
    assert response.status_code == 400
    assert not AuthorizationCode.query.exists()


@cases(
    case("/oauth/authorize", {"client_id": "abc\x00"}, id="authorize client_id"),
    case("/oauth/authorize", {"resource": "https://x/\x00"}, id="authorize resource"),
    case("/oauth/token", {"client_id": "abc\x00"}, id="token client_id"),
    case("/oauth/token", {"code": "abc\x00"}, id="token code"),
    case("/oauth/revoke", {"client_id": "abc\x00"}, id="revoke client_id"),
)
def test_nul_character_in_a_request_value_is_not_a_server_error(path, changes):
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    form_data = {
        "/oauth/authorize": {
            "action": "approve",
            "response_type": "code",
            "resource": RESOURCE,
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
        },
        "/oauth/token": {
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
            "code_verifier": verifier,
        },
        "/oauth/revoke": {"token": "nope", "client_id": public_app.client_id},
    }[path]

    response = login_as(user).post(path, form_data={**form_data, **changes})

    assert response.status_code in (400, 401)


# -- Token endpoint --


def test_token_public_client_exchange_without_secret():
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)

    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200
    data = response.json_data
    assert data["token_type"] == "Bearer"
    assert data["access_token"]
    assert data["refresh_token"]
    assert "no-store" in response.headers.get("Cache-Control", "")
    # Stored hashed, not as the plaintext we returned.
    assert not AccessToken.query.filter(token_hash=data["access_token"]).exists()


def test_token_unknown_client_rejected():
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": "does-not-exist",
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 401
    assert response.json_data["error"] == "invalid_client"


def test_token_code_cannot_be_redeemed_by_another_client():
    # The code lookup is scoped by application, so a code stolen by a
    # different (valid) client is useless — guards against cross-client theft.
    user = make_user()
    public_app = make_public_app()
    thief = OAuthApplication.query.create(name="Thief", redirect_uris=REDIRECT_URI)
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": thief.client_id,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_token_pkce_failure():
    user = make_user()
    public_app = make_public_app()
    _, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
            "code_verifier": "wrong-verifier",
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_token_non_ascii_code_verifier_is_invalid_grant():
    user = make_user()
    public_app = make_public_app()
    _, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
            "code_verifier": "v\u00e9rifier",
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_token_code_is_single_use():
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    payload = {
        "grant_type": "authorization_code",
        "code": auth_code.code,
        "redirect_uri": REDIRECT_URI,
        "client_id": public_app.client_id,
        "code_verifier": verifier,
    }
    client = Client()
    assert client.post("/oauth/token", form_data=payload).status_code == 200
    assert client.post("/oauth/token", form_data=payload).status_code == 400


def test_token_expired_code_rejected():
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = AuthorizationCode.query.create(
        application=public_app,
        user=user,
        redirect_uri=REDIRECT_URI,
        scope="",
        code_challenge=challenge,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_token_redirect_uri_must_match():
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": "http://localhost:3000/evil",
            "client_id": public_app.client_id,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 400


def test_token_missing_verifier_rejected():
    user = make_user()
    public_app = make_public_app()
    _, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": auth_code.code,
            "redirect_uri": REDIRECT_URI,
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 400
    assert "code_verifier" in response.json_data["error_description"]


def test_token_unsupported_grant_type():
    public_app = make_public_app()
    response = Client().post(
        "/oauth/token",
        form_data={"grant_type": "implicit", "client_id": public_app.client_id},
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "unsupported_grant_type"


# -- Refresh token rotation --


def test_refresh_rotation():
    user = make_user()
    public_app = make_public_app()
    old_access, old_refresh = issue_token_pair(public_app, user)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refresh-value",
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 200
    data = response.json_data
    assert data["access_token"] != "access-value"
    assert data["refresh_token"] != "refresh-value"

    old_access.refresh_from_db()
    old_refresh.refresh_from_db()
    assert old_access.revoked is True
    assert old_refresh.revoked is True


def test_revoked_refresh_rejected():
    user = make_user()
    public_app = make_public_app()
    _, old_refresh = issue_token_pair(public_app, user)
    old_refresh.revoked = True
    old_refresh.update(fields=["revoked"])
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refresh-value",
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_expired_refresh_rejected():
    user = make_user()
    public_app = make_public_app()
    _, old_refresh = issue_token_pair(public_app, user)
    old_refresh.expires_at = timezone.now() - timedelta(minutes=1)
    old_refresh.update(fields=["expires_at"])
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refresh-value",
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 400


def test_refresh_token_is_single_use():
    # OAuth 2.1 rotation: re-presenting a refresh token after it rotated
    # away is rejected (the canonical replay property, as one sequence).
    user = make_user()
    public_app = make_public_app()
    issue_token_pair(public_app, user)
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-value",
        "client_id": public_app.client_id,
    }
    client = Client()
    assert client.post("/oauth/token", form_data=payload).status_code == 200
    replay = client.post("/oauth/token", form_data=payload)
    assert replay.status_code == 400
    assert replay.json_data["error"] == "invalid_grant"


def test_refresh_cannot_be_used_by_another_client():
    user = make_user()
    public_app = make_public_app()
    thief = OAuthApplication.query.create(name="Thief", redirect_uris=REDIRECT_URI)
    issue_token_pair(public_app, user)
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refresh-value",
            "client_id": thief.client_id,
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


def test_refresh_with_non_ascii_token_is_invalid_grant():
    public_app = make_public_app()
    issue_token_pair(public_app, make_user())
    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refr\u00e9sh-\U0001f511",
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"


# -- Revocation (RFC 7009) --


def test_revoke_access_token():
    user = make_user()
    public_app = make_public_app()
    access, _ = issue_token_pair(public_app, user)
    response = Client().post(
        "/oauth/revoke",
        form_data={"token": "access-value", "client_id": public_app.client_id},
    )
    assert response.status_code == 200
    access.refresh_from_db()
    assert access.revoked is True


def test_revoke_refresh_cascades_to_access():
    user = make_user()
    public_app = make_public_app()
    access, refresh = issue_token_pair(public_app, user)
    response = Client().post(
        "/oauth/revoke",
        form_data={"token": "refresh-value", "client_id": public_app.client_id},
    )
    assert response.status_code == 200
    refresh.refresh_from_db()
    access.refresh_from_db()
    assert refresh.revoked is True
    assert access.revoked is True


def test_revoke_unknown_token_is_200():
    public_app = make_public_app()
    response = Client().post(
        "/oauth/revoke",
        form_data={"token": "nope", "client_id": public_app.client_id},
    )
    assert response.status_code == 200


def test_revoke_non_ascii_token_is_200():
    user = make_user()
    public_app = make_public_app()
    access, refresh = issue_token_pair(public_app, user)
    response = Client().post(
        "/oauth/revoke",
        form_data={
            "token": "t\u00f6k\u00e9n-\U0001f511",
            "client_id": public_app.client_id,
        },
    )
    assert response.status_code == 200
    access.refresh_from_db()
    refresh.refresh_from_db()
    assert access.revoked is False
    assert refresh.revoked is False


# -- Full end-to-end flow (DCR → authorize → token → refresh → revoke) --


def test_dcr_then_full_public_client_flow():
    user = make_user()
    client = login_as(user)
    register = Client().post(
        "/oauth/register",
        json_data={
            "redirect_uris": [REDIRECT_URI],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
        },
    )
    client_id = register.json_data["client_id"]

    verifier, challenge = generate_pkce_pair()
    approve = client.post(
        "/oauth/authorize",
        form_data={
            "action": "approve",
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": "read",
            "state": "s",
            "resource": "https://mcp.example.com/mcp",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    code = authorization_response_params(approve)["code"]

    tokens = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200
    access_token = tokens.json_data["access_token"]
    refresh_token = tokens.json_data["refresh_token"]

    # Token is audience-bound to the resource from the authorize request.
    from plain.oauthserver import validate_access_token

    stored = validate_access_token(access_token, resource="https://mcp.example.com/mcp")
    assert stored is not None
    assert stored.user.id == user.id

    refreshed = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    assert refreshed.status_code == 200

    revoke = Client().post(
        "/oauth/revoke",
        form_data={
            "token": refreshed.json_data["access_token"],
            "client_id": client_id,
        },
    )
    assert revoke.status_code == 200
    assert RefreshToken.query.filter(application__client_id=client_id).count() == 2


# -- Resource indicators (RFC 8707) --


def test_authorize_requires_a_resource():
    # Every token is bound to one resource, and validate_access_token needs a
    # match, so a request without one would only produce tokens that never work.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = {
        "response_type": "code",
        "client_id": public_app.client_id,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }

    page = client.get("/oauth/authorize", query_params=params)
    approve = client.post("/oauth/authorize", form_data={**params, "action": "approve"})

    assert "Missing resource" in page.text
    assert "<form" not in page.text
    assert approve.status_code == 400
    assert not AuthorizationCode.query.exists()


@cases(
    case("/mcp", id="relative"),
    case("https://mcp.example.com/mcp#frag", id="fragment"),
    case("urn:example:mcp", id="not http"),
    case("javascript:alert(1)", id="javascript"),
    case("https:///mcp", id="no host"),
    case("https://mcp.example.com/a b", id="space"),
    case("https://mcp.example.com/" + "a" * 2000, id="too long"),
)
def test_authorize_rejects_an_invalid_resource(resource):
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = {
        "response_type": "code",
        "client_id": public_app.client_id,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": resource,
    }

    page = client.get("/oauth/authorize", query_params=params)
    approve = client.post("/oauth/authorize", form_data={**params, "action": "approve"})

    assert "Invalid resource" in page.text
    assert approve.status_code == 400
    assert not AuthorizationCode.query.exists()


def test_approved_code_carries_the_resource():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    client.post(
        "/oauth/authorize",
        form_data={
            "response_type": "code",
            "client_id": public_app.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "action": "approve",
        },
    )
    assert AuthorizationCode.query.get().resource == RESOURCE


@cases(
    case(None, 200, id="resource omitted"),
    case(RESOURCE, 200, id="same resource"),
    case("https://other.example.com/mcp", 400, id="other resource"),
)
def test_token_exchange_resource_must_match_the_authorized_one(resource, status):
    user = make_user()
    public_app = make_public_app()
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(public_app, user, challenge)
    form = {
        "grant_type": "authorization_code",
        "code": auth_code.code,
        "redirect_uri": REDIRECT_URI,
        "client_id": public_app.client_id,
        "code_verifier": verifier,
    }
    if resource is not None:
        form["resource"] = resource

    response = Client().post("/oauth/token", form_data=form)

    assert response.status_code == status
    if status == 400:
        assert response.json_data["error"] == "invalid_target"
        assert not AccessToken.query.exists()
    else:
        assert AccessToken.query.get().resource == RESOURCE


@cases(
    case(None, 200, id="resource omitted"),
    case(RESOURCE, 200, id="same resource"),
    case("https://other.example.com/mcp", 400, id="other resource"),
)
def test_refresh_resource_must_match_the_authorized_one(resource, status):
    user = make_user()
    public_app = make_public_app()
    _, old_refresh = issue_token_pair(public_app, user)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-value",
        "client_id": public_app.client_id,
    }
    if resource is not None:
        form["resource"] = resource

    response = Client().post("/oauth/token", form_data=form)

    assert response.status_code == status
    old_refresh.refresh_from_db()
    if status == 400:
        assert response.json_data["error"] == "invalid_target"
        # A refused request doesn't use up the refresh token.
        assert old_refresh.revoked is False
    else:
        assert old_refresh.revoked is True


def test_refresh_of_a_grant_without_a_resource_asks_to_authorize_again():
    # Grants from before resources were required issue tokens that can't
    # validate anywhere. Refusing the refresh sends the client back through
    # authorization instead of handing it more of them.
    user = make_user()
    public_app = make_public_app()
    issue_token_pair(public_app, user, resource="")

    response = Client().post(
        "/oauth/token",
        form_data={
            "grant_type": "refresh_token",
            "refresh_token": "refresh-value",
            "client_id": public_app.client_id,
        },
    )

    assert response.status_code == 400
    assert response.json_data["error"] == "invalid_grant"
    assert AccessToken.query.count() == 1
