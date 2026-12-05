"""Contract tests for Client ID Metadata Document clients (MCP SEP-991).

A client_id that is an HTTPS URL names a metadata document the client hosts.
These tests drive the flow through the HTTP endpoints with the document fetch
replaced, using frozen copies of the documents Claude, Claude Code, ChatGPT,
and VS Code serve.
"""

import re
from datetime import timedelta

from oauth_cimd_helpers import (
    CHATGPT_REDIRECT,
    CHATGPT_URL,
    CLAUDE_CODE_URL,
    CLAUDE_DOCUMENT,
    CLAUDE_REDIRECT,
    CLAUDE_URL,
    VSCODE_URL,
    authorize_params,
    fake_metadata_fetch,
)
from oauth_helpers import (
    authorization_response_location,
    authorization_response_params,
    generate_pkce_pair,
    issue_token_pair,
    login_as,
    make_auth_code,
    make_public_app,
    make_user,
)
from plain.oauthserver import validate_access_token
from plain.oauthserver.cimd import ClientMetadataError
from plain.oauthserver.models import AuthorizationCode, OAuthApplication
from plain.testing import Client, ClientResponse, case, cases, override_settings
from plain.utils import timezone

TRANSIENT_FAILURE = ClientMetadataError(
    "The client's metadata document responded with status 503", transient=True
)
NOT_FOUND_FAILURE = ClientMetadataError(
    "The client's metadata document responded with status 404"
)


def consent_heading(response: ClientResponse) -> str:
    """The consent page's `<h1>`, as HTML."""
    match = re.search(r"<h1>(.*?)</h1>", response.text, re.DOTALL)
    assert match is not None, "The response is not a consent page"
    return match.group(1)


def error_message(response: ClientResponse) -> str:
    """The message on the authorization error page, as HTML."""
    match = re.search(r'<p class="error">(.*?)</p>', response.text, re.DOTALL)
    assert match is not None, "The response is not an error page"
    return match.group(1)


def has_consent_form(response: ClientResponse) -> bool:
    return "<form" in response.text


def store_claude(
    *,
    fetched_ago: timedelta = timedelta(minutes=5),
    expired: bool = False,
) -> OAuthApplication:
    """A stored row for Claude's document, as left by an earlier authorization."""
    now = timezone.now()
    return OAuthApplication.query.create(
        client_id=CLAUDE_URL,
        name="Claude",
        redirect_uris=CLAUDE_REDIRECT,
        metadata_fetched_at=now - fetched_ago,
        metadata_expires_at=(
            now - timedelta(seconds=1) if expired else now + timedelta(hours=1)
        ),
    )


# -- Authorization server metadata --


def test_metadata_advertises_client_id_metadata_documents():
    data = Client().get("/.well-known/oauth-authorization-server").json_data
    # Claude requires both of these before it uses a metadata document.
    assert data["client_id_metadata_document_supported"] is True
    assert "none" in data["token_endpoint_auth_methods_supported"]


def test_metadata_omits_client_id_metadata_documents_when_disabled():
    with override_settings(OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS=False):
        data = Client().get("/.well-known/oauth-authorization-server").json_data
    assert "client_id_metadata_document_supported" not in data


# -- End to end --


def test_claude_full_flow_without_registration():
    user = make_user()
    client = login_as(user)
    verifier, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )
        assert consent.status_code == 200
        assert has_consent_form(consent)
        assert fetch.calls == [CLAUDE_URL]

        approve = client.post(
            "/oauth/authorize",
            form_data=authorize_params(
                CLAUDE_URL,
                CLAUDE_REDIRECT,
                challenge,
                action="approve",
                resource="https://mcp.example.com/mcp",
            ),
        )
        assert approve.status_code == 200
        location = authorization_response_location(approve)
        assert location.startswith(CLAUDE_REDIRECT + "?")
        response_params = authorization_response_params(approve)
        assert response_params["state"] == "s"
        assert response_params["iss"] == "https://testserver"
        # The stored document is fresh, so the POST didn't fetch again.
        assert fetch.calls == [CLAUDE_URL]

        tokens = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "authorization_code",
                "code": response_params["code"],
                "redirect_uri": CLAUDE_REDIRECT,
                "client_id": CLAUDE_URL,
                "code_verifier": verifier,
            },
        )
        assert tokens.status_code == 200
        access_token = tokens.json_data["access_token"]
        refresh_token = tokens.json_data["refresh_token"]

        stored = validate_access_token(
            access_token, resource="https://mcp.example.com/mcp"
        )
        assert stored is not None
        assert stored.user.id == user.id
        assert stored.application.client_id == CLAUDE_URL

        refreshed = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CLAUDE_URL,
            },
        )
        assert refreshed.status_code == 200

        revoke = Client().post(
            "/oauth/revoke",
            form_data={
                "token": refreshed.json_data["access_token"],
                "client_id": CLAUDE_URL,
            },
        )
        assert revoke.status_code == 200

        # One row for the client, and the token endpoints never fetched.
        assert OAuthApplication.query.filter(client_id=CLAUDE_URL).count() == 1
        assert fetch.calls == [CLAUDE_URL]


@cases(
    "http://localhost:3118/callback",
    "http://127.0.0.1:52000/callback",
    "http://localhost/callback",
)
def test_claude_code_portless_loopback_redirect_uris_match_any_port(redirect_uri):
    # Claude Code's document lists "http://localhost/callback" and
    # "http://127.0.0.1/callback"; it listens on a port chosen at run time.
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_CODE_URL, redirect_uri, challenge),
        )
        assert consent.status_code == 200
        assert has_consent_form(consent)

        approve = client.post(
            "/oauth/authorize",
            form_data=authorize_params(
                CLAUDE_CODE_URL, redirect_uri, challenge, action="approve"
            ),
        )
    assert approve.status_code == 200
    assert authorization_response_location(approve).startswith(redirect_uri + "?code=")


@cases(
    case(CHATGPT_URL, CHATGPT_REDIRECT, "chatgpt.com", "ChatGPT", id="ChatGPT"),
    case(
        VSCODE_URL,
        "http://127.0.0.1:33418/",
        "vscode.dev",
        "Visual Studio Code",
        id="VS Code loopback",
    ),
    case(
        VSCODE_URL,
        "https://vscode.dev/redirect",
        "vscode.dev",
        "Visual Studio Code",
        id="VS Code web",
    ),
)
def test_other_clients_documents_are_accepted(client_id, redirect_uri, host, name):
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(client_id, redirect_uri, challenge),
        )
    assert consent.status_code == 200
    assert has_consent_form(consent)
    assert f'<span class="app-name">{host}</span>' in consent_heading(consent)
    assert f"calls itself <strong>{name}</strong>" in consent.text


def test_deny_returns_access_denied_to_the_client():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        deny = client.post(
            "/oauth/authorize",
            form_data=authorize_params(
                CLAUDE_URL, CLAUDE_REDIRECT, challenge, action="deny"
            ),
        )
    assert deny.status_code == 200
    assert authorization_response_location(deny).startswith(CLAUDE_REDIRECT + "?")
    assert authorization_response_params(deny) == {
        "error": "access_denied",
        "state": "s",
        "iss": "https://testserver",
    }
    assert not AuthorizationCode.query.exists()


def test_stored_document_is_reused_while_fresh():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        for _ in range(3):
            response = client.get(
                "/oauth/authorize",
                query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
            )
            assert response.status_code == 200
    assert fetch.calls == [CLAUDE_URL]
    assert OAuthApplication.query.filter(client_id=CLAUDE_URL).count() == 1


# -- Consent page --


def test_consent_leads_with_the_host_for_a_metadata_document_client():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    # The host that serves the document is verified. The name is only what
    # the document claims, so it is not in the heading.
    heading = consent_heading(consent)
    assert '<span class="app-name">claude.ai</span>' in heading
    assert "Claude" not in heading
    assert "calls itself <strong>Claude</strong>" in consent.text
    assert "sent back to <strong>claude.ai</strong>" in consent.text
    assert "runs on your own computer" not in consent.text


def test_consent_keeps_the_name_in_the_heading_for_a_registered_client():
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                public_app.client_id, "http://localhost:3000/callback", challenge
            ),
        )

    assert consent.status_code == 200
    assert '<span class="app-name">Test App</span>' in consent_heading(consent)
    assert "calls itself" not in consent.text
    assert "sent back to <strong>localhost</strong>" in consent.text
    # A registered client_id is looked up, never fetched.
    assert fetch.calls == []


def test_consent_warns_when_a_metadata_document_client_is_loopback_only():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                CLAUDE_CODE_URL, "http://localhost:3118/callback", challenge
            ),
        )

    assert '<span class="app-name">claude.ai</span>' in consent_heading(consent)
    assert "calls itself <strong>Claude Code</strong>" in consent.text
    assert "runs on your own computer" in consent.text


def test_consent_warns_when_a_registered_client_is_loopback_only():
    application = OAuthApplication.query.create(
        name="Local CLI",
        redirect_uris="http://127.0.0.1/callback http://[::1]/callback",
    )
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    consent = client.get(
        "/oauth/authorize",
        query_params=authorize_params(
            application.client_id, "http://127.0.0.1:9000/callback", challenge
        ),
    )
    assert "runs on your own computer" in consent.text


def test_consent_does_not_warn_when_a_client_also_has_an_https_redirect_uri():
    # VS Code lists a loopback URI and an HTTPS one. Test App does too.
    public_app = make_public_app()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        vscode = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                VSCODE_URL, "http://127.0.0.1:33418/", challenge
            ),
        )
    registered = client.get(
        "/oauth/authorize",
        query_params=authorize_params(
            public_app.client_id, "http://localhost:3000/callback", challenge
        ),
    )

    assert has_consent_form(vscode)
    assert "runs on your own computer" not in vscode.text
    assert has_consent_form(registered)
    assert "runs on your own computer" not in registered.text


def test_consent_escapes_the_client_name():
    document = {**CLAUDE_DOCUMENT, "client_name": "<script>alert(1)</script>"}
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch({CLAUDE_URL: document}):
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    assert has_consent_form(consent)
    assert "<script>alert(1)</script>" not in consent.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in consent.text


def test_consent_shows_the_client_name_without_control_or_bidi_characters():
    # U+202E reverses the text after it, which can make one name display as
    # another.
    document = {
        **CLAUDE_DOCUMENT,
        "client_name": "Trusted\u202e \x07App\u200b" + "x" * 300,
    }
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch({CLAUDE_URL: document}):
        consent = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    expected_name = ("Trusted App" + "x" * 300)[:100]
    assert f"calls itself <strong>{expected_name}</strong>" in consent.text
    assert "\u202e" not in consent.text
    assert "\u200b" not in consent.text
    assert "\x07" not in consent.text


# -- Refetching an expired document --


def test_expired_document_is_refetched_and_changes_applied():
    store_claude(fetched_ago=timedelta(hours=2), expired=True)
    second_redirect = "https://claude.ai/api/mcp/auth_callback2"
    renamed = {
        **CLAUDE_DOCUMENT,
        "client_name": "Claude (renamed)",
        "redirect_uris": [CLAUDE_REDIRECT, second_redirect],
    }
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch({CLAUDE_URL: renamed}) as fetch:
        response = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, second_redirect, challenge),
        )

    assert response.status_code == 200
    assert "calls itself <strong>Claude (renamed)</strong>" in response.text
    assert fetch.calls == [CLAUDE_URL]

    application = OAuthApplication.query.get(client_id=CLAUDE_URL)
    assert application.metadata_expires_at is not None
    assert application.metadata_expires_at > timezone.now()
    assert application.get_redirect_uris() == [CLAUDE_REDIRECT, second_redirect]


def test_refetched_document_can_remove_a_redirect_uri():
    application = store_claude(fetched_ago=timedelta(hours=2), expired=True)
    application.redirect_uris = f"{CLAUDE_REDIRECT} https://claude.ai/old_callback"
    application.update(fields=["redirect_uris"])
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        response = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                CLAUDE_URL, "https://claude.ai/old_callback", challenge
            ),
        )

    assert error_message(response) == "Invalid redirect_uri"
    assert not has_consent_form(response)


def test_transient_failure_serves_the_stored_document_and_delays_the_next_fetch():
    application = store_claude(fetched_ago=timedelta(days=2), expired=True)
    fetched_at = application.metadata_fetched_at
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        fetch.failure = TRANSIENT_FAILURE

        first = client.get("/oauth/authorize", query_params=params)
        assert first.status_code == 200
        assert has_consent_form(first)
        assert "calls itself <strong>Claude</strong>" in first.text
        assert fetch.calls == [CLAUDE_URL]

        # The stored document is trusted for about five more minutes, so the
        # client's failing server isn't asked again on every request.
        application.refresh_from_db()
        assert application.metadata_expires_at is not None
        remaining = application.metadata_expires_at - timezone.now()
        assert timedelta(minutes=4) < remaining <= timedelta(minutes=5)
        assert application.metadata_fetched_at == fetched_at

        second = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )
        assert has_consent_form(second)
        assert "code" in authorization_response_params(approve)
        assert fetch.calls == [CLAUDE_URL]


def test_fetch_is_retried_once_the_delay_after_a_transient_failure_has_passed():
    application = store_claude(fetched_ago=timedelta(days=2), expired=True)
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        fetch.failure = TRANSIENT_FAILURE
        client.get("/oauth/authorize", query_params=params)

        application.refresh_from_db()
        application.metadata_expires_at = timezone.now() - timedelta(seconds=1)
        application.update(fields=["metadata_expires_at"])
        fetch.failure = None

        response = client.get("/oauth/authorize", query_params=params)

    assert has_consent_form(response)
    assert fetch.calls == [CLAUDE_URL, CLAUDE_URL]
    application.refresh_from_db()
    assert application.metadata_fetched_at is not None
    assert timezone.now() - application.metadata_fetched_at < timedelta(minutes=1)


def test_transient_failure_beyond_the_grace_period_fails():
    store_claude(fetched_ago=timedelta(days=8), expired=True)
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        fetch.failure = TRANSIENT_FAILURE
        response = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    assert response.status_code == 200
    assert error_message(response) == (
        f"Could not use client_id {CLAUDE_URL}: "
        "The client&#39;s metadata document responded with status 503"
    )
    assert not has_consent_form(response)


def test_transient_failure_with_no_stored_document_fails():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        fetch.failure = TRANSIENT_FAILURE
        response = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    assert "Could not use client_id" in error_message(response)
    assert not has_consent_form(response)
    assert not OAuthApplication.query.filter(client_id=CLAUDE_URL).exists()


@cases(
    case(None, "responded with status 404", id="document is gone"),
    case(
        {**CLAUDE_DOCUMENT, "client_id": "https://claude.ai/oauth/other"},
        "client_id that does not match its URL",
        id="document is invalid",
    ),
    case(
        {**CLAUDE_DOCUMENT, "token_endpoint_auth_method": "client_secret_post"},
        "client secret method",
        id="document asks for a client secret",
    ),
)
def test_non_transient_failure_on_an_expired_document_fails_at_once(document, reason):
    # Fetched an hour ago, well inside the grace period that a transient
    # failure gets.
    application = store_claude(fetched_ago=timedelta(hours=1), expired=True)
    documents = {} if document is None else {CLAUDE_URL: document}
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch(documents) as fetch:
        response = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    assert response.status_code == 200
    assert "Could not use client_id" in error_message(response)
    assert reason in error_message(response)
    assert not has_consent_form(response)
    assert fetch.calls == [CLAUDE_URL]

    # The stored copy is forgotten, not deleted: tokens issued to the client
    # keep their row.
    application.refresh_from_db()
    assert application.metadata_fetched_at is None
    assert application.metadata_expires_at is None


def test_transient_failure_does_not_bring_back_a_document_that_became_invalid():
    store_claude(fetched_ago=timedelta(hours=1), expired=True)
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        fetch.failure = NOT_FOUND_FAILURE
        gone = client.get("/oauth/authorize", query_params=params)
        assert "status 404" in error_message(gone)

        fetch.failure = TRANSIENT_FAILURE
        outage = client.get("/oauth/authorize", query_params=params)
        assert "status 503" in error_message(outage)
        assert not has_consent_form(outage)

        fetch.failure = None
        restored = client.get("/oauth/authorize", query_params=params)
        assert has_consent_form(restored)

    assert fetch.calls == [CLAUDE_URL, CLAUDE_URL, CLAUDE_URL]
    application = OAuthApplication.query.get(client_id=CLAUDE_URL)
    assert application.metadata_fetched_at is not None
    assert application.metadata_expires_at is not None


# -- Token endpoint --


def test_token_endpoint_never_fetches_for_an_unknown_url_client():
    with fake_metadata_fetch() as fetch:
        response = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "authorization_code",
                "code": "x",
                "redirect_uri": CLAUDE_REDIRECT,
                "client_id": CLAUDE_URL,
                "code_verifier": "y",
            },
        )
    assert response.status_code == 401
    assert response.json_data["error"] == "invalid_client"
    assert fetch.calls == []


def test_token_endpoint_works_with_an_expired_document_and_never_fetches():
    # Nothing at the token endpoint depends on the document, so an expired
    # copy doesn't block a refresh and doesn't trigger a fetch.
    application = store_claude(fetched_ago=timedelta(days=3), expired=True)
    user = make_user()
    issue_token_pair(application, user)
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(
        application,
        user,
        challenge,
        redirect_uri=CLAUDE_REDIRECT,
        scope="offline_access",
    )

    with fake_metadata_fetch() as fetch:
        fetch.failure = TRANSIENT_FAILURE
        exchanged = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "authorization_code",
                "code": auth_code.code,
                "redirect_uri": CLAUDE_REDIRECT,
                "client_id": CLAUDE_URL,
                "code_verifier": verifier,
            },
        )
        refreshed = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": "refresh-value",
                "client_id": CLAUDE_URL,
            },
        )

    assert exchanged.status_code == 200
    assert refreshed.status_code == 200
    assert fetch.calls == []


def test_token_endpoint_refuses_a_client_whose_document_became_invalid():
    application = store_claude(fetched_ago=timedelta(hours=1), expired=True)
    user = make_user()
    access, _ = issue_token_pair(application, user)
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(
        application,
        user,
        challenge,
        redirect_uri=CLAUDE_REDIRECT,
        scope="offline_access",
    )
    client = login_as(user)
    params = authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge)
    code_payload = {
        "grant_type": "authorization_code",
        "code": auth_code.code,
        "redirect_uri": CLAUDE_REDIRECT,
        "client_id": CLAUDE_URL,
        "code_verifier": verifier,
    }
    refresh_payload = {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-value",
        "client_id": CLAUDE_URL,
    }

    with fake_metadata_fetch() as fetch:
        # An authorization attempt finds the client's document gone.
        fetch.failure = NOT_FOUND_FAILURE
        client.get("/oauth/authorize", query_params=params)

        for payload in (code_payload, refresh_payload):
            refused = Client().post("/oauth/token", form_data=payload)
            assert refused.status_code == 401
            assert refused.json_data == {
                "error": "invalid_client",
                "error_description": "Client metadata is no longer valid",
            }

        # Neither refusal spent the code or the refresh token, and both work
        # again after a fetch succeeds.
        fetch.failure = None
        assert has_consent_form(client.get("/oauth/authorize", query_params=params))
        exchanged = Client().post("/oauth/token", form_data=code_payload)
        refreshed = Client().post("/oauth/token", form_data=refresh_payload)
        assert exchanged.status_code == 200
        assert refreshed.status_code == 200

    access.refresh_from_db()
    assert access.revoked is True  # rotated by the refresh


def test_revocation_works_for_a_client_whose_document_became_invalid():
    application = store_claude(fetched_ago=timedelta(hours=1), expired=True)
    user = make_user()
    access, refresh = issue_token_pair(application, user)
    client = login_as(user)
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        fetch.failure = NOT_FOUND_FAILURE
        client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )
        revoke = Client().post(
            "/oauth/revoke",
            form_data={"token": "refresh-value", "client_id": CLAUDE_URL},
        )

    assert revoke.status_code == 200
    access.refresh_from_db()
    refresh.refresh_from_db()
    assert access.revoked is True
    assert refresh.revoked is True


# -- Rejections --


def test_unfetchable_document_is_shown_to_the_user_not_redirected():
    unknown = "https://claude.ai/oauth/does-not-exist"
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(unknown, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        page = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )

    assert page.status_code == 200
    assert error_message(page) == (
        f"Could not use client_id {unknown}: "
        "The client&#39;s metadata document responded with status 404"
    )
    assert not has_consent_form(page)
    assert approve.status_code == 400
    assert approve.json_data["error"] == "invalid_request"
    assert "status 404" in approve.json_data["error_description"]
    assert fetch.calls == [unknown, unknown]
    assert not OAuthApplication.query.filter(client_id=unknown).exists()
    assert not AuthorizationCode.query.exists()


def test_redirect_uri_not_in_the_document_is_refused():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_URL, "https://evil.example.com/cb", challenge)

    with fake_metadata_fetch():
        page = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )

    assert error_message(page) == "Invalid redirect_uri"
    assert not has_consent_form(page)
    assert approve.status_code == 400
    assert "evil.example.com" not in approve.text
    assert not AuthorizationCode.query.exists()


@cases(
    ("https://claude.ai/oauth/../metadata", "dot segments"),
    ("https://claude.ai/oauth/metadata?x=1", "query string"),
    ("https://claude.ai/oauth/metadata;x=1", "semicolon"),
    ("https://user@claude.ai/oauth/metadata", "credentials"),
    ("https://169.254.169.254/latest/meta-data", "not an IP address"),
    ("https://[::1]/client", "not an IP address"),
    ("https://localhost/client", "public hostname"),
    ("https://printer.lan/client", "public hostname"),
    ("https://router.home.arpa/client", "public hostname"),
    ("https://exämple.com/client", "must be ASCII"),
    ("https://[x]/client", "malformed"),
    ("https://[evil.com]/client", "malformed"),
    ("https://evil.com]/client", "malformed"),
    ("https://claude.ai", "must have a path"),
)
def test_invalid_client_id_url_is_refused_without_a_fetch(client_id, reason):
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(client_id, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        page = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )

    assert page.status_code == 200
    assert "Could not use client_id" in error_message(page)
    assert reason in error_message(page)
    assert not has_consent_form(page)
    assert approve.status_code == 400
    assert reason in approve.json_data["error_description"]
    assert fetch.calls == []
    assert not OAuthApplication.query.exists()


def test_error_page_escapes_the_client_id():
    client_id = "https://claude.ai/<script>alert(1)</script>"
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch():
        page = client.get(
            "/oauth/authorize",
            query_params=authorize_params(client_id, CLAUDE_REDIRECT, challenge),
        )

    assert "Could not use client_id" in error_message(page)
    assert "<script>alert(1)</script>" not in page.text


@cases(
    case("/oauth/authorize", "https://testserver/client.json", id="default host"),
    case(
        "https://app.example.com/oauth/authorize",
        "https://app.example.com/oauth/client.json",
        id="public host",
    ),
    case(
        "https://app.example.com/oauth/authorize",
        "https://APP.Example.com/oauth/client.json",
        id="host in another case",
    ),
    case(
        "https://app.example.com:8443/oauth/authorize",
        "https://app.example.com:8443/oauth/client.json",
        id="host with a port",
    ),
)
def test_client_id_on_this_server_is_refused_without_a_fetch(authorize_url, client_id):
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(client_id, CLAUDE_REDIRECT, challenge)

    with fake_metadata_fetch() as fetch:
        page = client.get(authorize_url, query_params=params)
        approve = client.post(authorize_url, form_data={**params, "action": "approve"})

    assert page.status_code == 200
    assert error_message(page) == "client_id must not be on this server"
    assert approve.status_code == 400
    assert fetch.calls == []


@cases(
    case("https://app.example.com:443/oauth/client.json", id="default port"),
    case("https://app.example.com./oauth/client.json", id="trailing dot"),
)
def test_client_id_on_this_server_is_refused_however_the_host_is_written(client_id):
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch() as fetch:
        page = client.get(
            "https://app.example.com/oauth/authorize",
            query_params=authorize_params(client_id, CLAUDE_REDIRECT, challenge),
        )

    assert error_message(page) == "client_id must not be on this server"
    assert fetch.calls == []


@cases(
    "http://[x]/cb",
    "https://[x]/cb",
    "https://evil.com]/cb",
    "http://evil.com\\@localhost/callback",
    "",
)
def test_malformed_redirect_uri_is_refused_for_a_metadata_document_client(
    redirect_uri,
):
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_CODE_URL, redirect_uri, challenge)

    with fake_metadata_fetch():
        page = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )

    assert page.status_code == 200
    assert error_message(page) == "Invalid redirect_uri"
    assert not has_consent_form(page)
    assert approve.status_code == 400
    assert approve.json_data["error_description"] == "Invalid redirect_uri"
    assert not AuthorizationCode.query.exists()


def test_document_with_a_nul_in_a_redirect_uri_is_refused():
    document = {**CLAUDE_DOCUMENT, "redirect_uris": ["https://claude.ai/cb\x00"]}
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with fake_metadata_fetch({CLAUDE_URL: document}):
        page = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )

    assert "Could not use client_id" in error_message(page)
    assert not OAuthApplication.query.exists()


# -- Settings --

URL_CLIENTS_REFUSED = (
    case({"OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS": False}, id="disabled"),
    case(
        {"OAUTH_SERVER_CLIENT_ID_METADATA_ALLOWED_HOSTS": ["chatgpt.com"]},
        id="host not allowed",
    ),
    case(
        {"OAUTH_SERVER_CLIENT_ID_METADATA_ALLOWED_HOSTS": []},
        id="no hosts allowed",
    ),
)


@cases(*URL_CLIENTS_REFUSED)
def test_authorize_treats_a_url_client_as_unknown_when_settings_refuse_it(settings):
    # The row is already stored and fresh. The settings still refuse it.
    store_claude()
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()
    params = authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge)

    with override_settings(**settings), fake_metadata_fetch() as fetch:
        page = client.get("/oauth/authorize", query_params=params)
        approve = client.post(
            "/oauth/authorize", form_data={**params, "action": "approve"}
        )

    assert page.status_code == 200
    assert error_message(page) == f"Unknown client_id: {CLAUDE_URL}"
    assert not has_consent_form(page)
    assert approve.status_code == 400
    assert approve.json_data["error_description"] == f"Unknown client_id: {CLAUDE_URL}"
    assert fetch.calls == []
    assert not AuthorizationCode.query.exists()


@cases(*URL_CLIENTS_REFUSED)
def test_token_endpoint_refuses_a_url_client_when_settings_refuse_it(settings):
    application = store_claude()
    user = make_user()
    access, refresh = issue_token_pair(application, user)
    verifier, challenge = generate_pkce_pair()
    auth_code = make_auth_code(
        application,
        user,
        challenge,
        redirect_uri=CLAUDE_REDIRECT,
        scope="offline_access",
    )

    with override_settings(**settings), fake_metadata_fetch() as fetch:
        refreshed = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": "refresh-value",
                "client_id": CLAUDE_URL,
            },
        )
        exchanged = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "authorization_code",
                "code": auth_code.code,
                "redirect_uri": CLAUDE_REDIRECT,
                "client_id": CLAUDE_URL,
                "code_verifier": verifier,
            },
        )

    for response in (refreshed, exchanged):
        assert response.status_code == 401
        assert response.json_data["error"] == "invalid_client"
    assert fetch.calls == []
    # Nothing was spent or rotated.
    access.refresh_from_db()
    refresh.refresh_from_db()
    auth_code.refresh_from_db()
    assert access.revoked is False
    assert refresh.revoked is False
    assert auth_code.used is False


@cases(*URL_CLIENTS_REFUSED)
def test_revocation_still_works_for_a_url_client_when_settings_refuse_it(settings):
    application = store_claude()
    access, refresh = issue_token_pair(application, make_user())

    with override_settings(**settings), fake_metadata_fetch() as fetch:
        revoke = Client().post(
            "/oauth/revoke",
            form_data={"token": "refresh-value", "client_id": CLAUDE_URL},
        )

    assert revoke.status_code == 200
    assert fetch.calls == []
    access.refresh_from_db()
    refresh.refresh_from_db()
    assert access.revoked is True
    assert refresh.revoked is True


def test_allowed_hosts_permits_a_listed_host():
    client = login_as(make_user())
    _, challenge = generate_pkce_pair()

    with (
        override_settings(OAUTH_SERVER_CLIENT_ID_METADATA_ALLOWED_HOSTS=["claude.ai"]),
        fake_metadata_fetch() as fetch,
    ):
        allowed = client.get(
            "/oauth/authorize",
            query_params=authorize_params(CLAUDE_URL, CLAUDE_REDIRECT, challenge),
        )
        subdomain = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                "https://evil.claude.ai/client.json", CLAUDE_REDIRECT, challenge
            ),
        )
        suffix = client.get(
            "/oauth/authorize",
            query_params=authorize_params(
                "https://notclaude.ai/client.json", CLAUDE_REDIRECT, challenge
            ),
        )

    assert has_consent_form(allowed)
    # The setting lists exact hostnames: a subdomain or a longer name isn't one.
    assert "Unknown client_id" in error_message(subdomain)
    assert "Unknown client_id" in error_message(suffix)
    assert fetch.calls == [CLAUDE_URL]


def test_registered_clients_are_unaffected_by_disabling_metadata_documents():
    public_app = make_public_app()
    issue_token_pair(public_app, make_user())

    with override_settings(OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS=False):
        refreshed = Client().post(
            "/oauth/token",
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": "refresh-value",
                "client_id": public_app.client_id,
            },
        )
    assert refreshed.status_code == 200
