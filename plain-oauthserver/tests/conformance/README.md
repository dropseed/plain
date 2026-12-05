# OAuth 2.1 Conformance Testing

This directory contains configuration for running the [OpenID Foundation Conformance Suite](https://gitlab.com/openid/conformance-suite/) against the plain-oauthserver.

## Quick start

### 1. Start the conformance suite

```bash
docker compose -f tests/conformance/docker-compose.yml up -d
```

The conformance suite UI will be available at `http://localhost:9999`.

### 2. Start a Plain server with plain-oauthserver installed

Use the `example/` app at the repo root (or any Plain app with `plain.oauthserver` installed and the `OAuthServerRouter` / `OAuthWellKnownRouter` mounted):

```bash
cd example
uv run plain dev
```

This typically runs at `https://<project>.localhost:8443`.

### 3. Create a test OAuth application

This server only issues **public** clients (PKCE, no secret), so create one
without a secret:

```bash
uv run plain shell -c "
from plain.oauthserver.models import OAuthApplication
app = OAuthApplication(
    name='Conformance Suite',
    redirect_uris='https://localhost.emobix.co.uk:8443/test/a/plain-oauth/callback',
)
app.create()
print(f'client_id: {app.client_id}')
"
```

### 4. Configure the conformance test

In the conformance suite UI:

1. Create a new test plan
2. Select "OAuth Authorization Server" test
3. Configure:
    - **Server metadata URL**: `https://<project>.localhost:8443/.well-known/oauth-authorization-server`
    - **Client ID**: from step 3
    - **Client authentication**: `none` (public client; PKCE is the proof)

### 5. Run the tests

Click "Run" in the conformance suite. It will test each endpoint against the OAuth 2.1 specification.

## MCP conformance suite

The [MCP conformance suite](https://github.com/modelcontextprotocol/conformance) has an authorization-server mode with two scenarios: `authorization-server-metadata-endpoint` (RFC 8414 metadata, including `client_id_metadata_document_supported`) and `authorization-code-grant` (a real PKCE flow, checking `state`, `iss`, and the token response). It's only in the `alpha` dist-tag so far (`0.2.0-alpha.12`); the `latest` release has no `authorization` command.

The grant scenario prints an authorize URL and waits for someone to log in and approve in a browser. [`mcp_conformance.py`](./mcp_conformance.py) plays that browser, so the whole run is unattended. Run it from an app with `plain.oauthserver` mounted and a dev server or tunnel running (the `example/` app mounts it, with an OAuth-protected MCP endpoint at `/mcp-oauth`):

```bash
cd example
uv run python ../plain-oauthserver/tests/conformance/mcp_conformance.py \
    --issuer https://plain-example.plaintunnel.com \
    --resource https://plain-example.plaintunnel.com/mcp-oauth \
    --email you@example.com
```

By default the client is Claude Code's hosted metadata document (`https://claude.ai/oauth/claude-code-client-metadata`), so the run also exercises the metadata-document fetch. It needs a public URL for that reason: the server won't fetch from, or be reached at, a loopback address. Claude Code's document lists `http://127.0.0.1/callback` without a port, and loopback redirect URIs match regardless of port, so the suite's `http://127.0.0.1:3000/callback` is accepted. Pass `--client-id dcr` to register a client dynamically instead.

Note that the scenarios have to run together: `authorization-code-grant` reads the metadata scenario's result, so `--scenario authorization-code-grant` on its own fails with "Invalid authorization server metadata".

`doctor.py` also probes the metadata-document path: it asserts the two metadata fields Claude checks before choosing it, then sends an authorize request with Claude's `client_id` and confirms the server resolves it instead of reporting an unknown client.

## What's tested

The conformance suite verifies:

- Authorization server metadata is correct (RFC 8414)
- Authorization endpoint behavior (RFC 6749 §4.1)
- PKCE support and enforcement (RFC 7636)
- Token endpoint (authorization code exchange, refresh)
- Token revocation (RFC 7009)
- Error response format
- Security requirements (CSRF, state parameter, etc.)
