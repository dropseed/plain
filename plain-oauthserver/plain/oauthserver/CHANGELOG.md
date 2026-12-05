# plain-oauthserver changelog

## [0.3.1](https://github.com/dropseed/plain/releases/plain-oauthserver@0.3.1) (2026-12-05)

### What's changed

- Requires `plain.postgres` 0.122.0. The models annotate fields with names imported only for type checking (`User`, `datetime`), and the plain-postgres 0.121.0 preflight evaluated those annotations and raised `NameError`. 0.122.0 reads them without evaluating ([c029694a29](https://github.com/dropseed/plain/commit/c029694a29))

### Upgrade instructions

- Upgrade `plain.postgres` to 0.122.0 or newer if you haven't.

## [0.3.0](https://github.com/dropseed/plain/releases/plain-oauthserver@0.3.0) (2026-12-05)

### What's changed

- A `client_id` can now be an HTTPS URL to a hosted Client ID Metadata Document (draft-ietf-oauth-client-id-metadata-document-03), which is what Claude's custom connector recommends and what Claude Code, ChatGPT, and VS Code use. Server metadata advertises `client_id_metadata_document_supported`. Dynamic registration still works as the fallback ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- New settings `OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS` (default `True`) and `OAUTH_SERVER_CLIENT_ID_METADATA_ALLOWED_HOSTS` (default `None`, meaning any public host) ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- Only `/authorize` fetches a client's document, using httpcore with a guarded connection: every DNS answer must be a public address, one 5 second deadline covers the whole fetch, no redirects or compression, a 5 KB cap, and at most 8 fetches at once. Proxy settings are not used ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- A fetched document is stored as an `OAuthApplication` row keyed by its URL (new `metadata_fetched_at` and `metadata_expires_at` fields) and cached per `Cache-Control`, between 5 minutes and 24 hours. When a refetch fails temporarily (timeout, 5xx, a 403, redirect, or HTML page from bot protection), the stored copy is used for up to 7 days, retried every 5 minutes. A 404/410 or an invalid document clears it, and the token endpoint refuses that client until a fetch succeeds ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- Turning metadata documents off, or leaving a host out of the allowlist, also stops new tokens (including refreshes) for those clients. Revocation is always allowed ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- Approving or denying on the consent screen now renders `oauthserver/redirect.html`, a page that navigates to the client, instead of a 302. Browsers apply CSP `form-action` to redirects after a form POST, so under `form-action 'self'` the Approve button did nothing ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- Authorization responses include `iss` (RFC 9207), and server metadata advertises `authorization_response_iss_parameter_supported` ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- The consent screen leads with the host of a metadata-document client (its `client_name` is self-asserted), shows the host the user returns to, and warns when every redirect URI is loopback. `authorize.html` receives `client_host`, `redirect_host`, and `loopback_only`, and `OAuthApplication.is_loopback_only()` is new ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- `validate_access_token()` requires `resource=`, and a token must have been issued for exactly that resource. Tokens issued without one no longer validate ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- `/authorize` requires a `resource` parameter (an absolute http(s) URL without a fragment). The token endpoint returns `invalid_target` for a `resource` other than the authorized one, and refuses to refresh a grant that has none, so that client authorizes again ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- A redirect URI is validated before a loopback port is ignored, so `http://evil.com\@127.0.0.1/cb` no longer matches a registered `http://127.0.0.1/cb` ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- NUL and control characters, non-ASCII tokens and code verifiers, and oversized `scope`, `resource`, `redirect_uris`, and `code_challenge` values return an OAuth error instead of a 500. A `code_challenge` must be 43 to 128 base64url characters ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- A dynamically registered `client_name` has control and bidi characters removed and is cut to 100 characters ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))
- New dependency on `httpcore` ([ba9cffb59c](https://github.com/dropseed/plain/commit/ba9cffb59c))

### Upgrade instructions

- Run `plain postgres sync` to apply migration `0002`, which adds two nullable columns to `OAuthApplication`.
- Pass `resource=` to every `validate_access_token()` call: the URL of the endpoint checking the token, such as `self.oauth_resource` in a `plain.mcp` `OAuthResourceServer`.
- If your app creates `AccessToken` rows itself (for an internal client, for example), set `resource` to the URL that will validate them.
- If you override `oauthserver/authorize.html`, show `client_host` in place of the application name when it is set, and consider showing `redirect_host` and the `loopback_only` warning.
- If you widened CSP `form-action` on the consent view so the redirect after Approve isn't blocked, that workaround is no longer needed.
- Tests or overrides that expect a 302 from the consent POST should now expect a 200 page whose link and meta refresh point at the client's redirect URI.
- The app's servers need outbound HTTPS to the hosts that serve client metadata documents (`claude.ai` for Claude). If that isn't possible, set `OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS = False` (or `PLAIN_OAUTH_SERVER_ALLOW_CLIENT_ID_METADATA_DOCUMENTS=false`) and clients fall back to dynamic registration.
- Existing connections keep working, except that a grant issued without a `resource` has to authorize again at its next refresh.

## [0.2.0](https://github.com/dropseed/plain/releases/plain-oauthserver@0.2.0) (2026-09-21)

### What's changed

- Uses `join()`, the renamed `select_related()`, and `select(RefreshToken.access_token.id, flat=True)` for the live access-token subquery in the cleanup chore (same query as the `values_list` it replaces), so it needs `plain.postgres` 0.121.0 ([7c69a908c3](https://github.com/dropseed/plain/commit/7c69a908c3)) ([2101653583](https://github.com/dropseed/plain/commit/2101653583))
- Requires Python 3.14 ([3f1590d33b](https://github.com/dropseed/plain/commit/3f1590d33b))

### Upgrade instructions

- Requires plain.postgres 0.121.0.
- Requires Python 3.14 — see the plain 0.165.0 upgrade instructions.

## [0.1.6](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.6) (2026-09-21)

### What's changed

- The token endpoint's code, refresh-token and application lookups, the revocation updates and the cleanup chores use typed `where()` conditions; SQL is unchanged ([8f4a537f1f](https://github.com/dropseed/plain/commit/8f4a537f1f))
- The `user` foreign keys on `AuthorizationCode`, `AccessToken` and `RefreshToken` are annotated `Field[User]`, following plain-postgres 0.120's rule for string-referenced foreign keys ([b072153088](https://github.com/dropseed/plain/commit/b072153088))

### Upgrade instructions

- Requires plain-postgres 0.120.0 or newer, which this release pins.

## [0.1.5](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.5) (2026-09-20)

### What's changed

- The token endpoint locks authorization codes and refresh tokens with `for_update()`, the new name for `select_for_update()` ([97f18f0699](https://github.com/dropseed/plain/commit/97f18f0699))
- The application, authorization code, access token and refresh token models use the typed `Field[T]` annotations from plain-postgres 0.119 ([acae922618](https://github.com/dropseed/plain/commit/acae922618))

### Upgrade instructions

- Requires plain-postgres 0.119.0 or newer, which this release pins.

## [0.1.4](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.4) (2026-08-12)

### What's changed

- `urls` declared as tuples; internal lint cleanups ([f52e18f532](https://github.com/dropseed/plain/commit/f52e18f532))

### Upgrade instructions

- No changes required.

## [0.1.3](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.3) (2026-08-02)

### What's changed

- Authorization redirects now pass an explicit `status_code=302` to `RedirectResponse`, per the new requirement in plain 0.155.0. Behavior is unchanged. ([caa718b4bf](https://github.com/dropseed/plain/commit/caa718b4bf))

### Upgrade instructions

- No changes required.

## [0.1.2](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.2) (2026-07-21)

### What's changed

- The `.well-known/oauth-authorization-server` metadata endpoint now serves 200 directly instead of a 308 redirect when the app sets `URLS_TRAILING_SLASH = True`. RFC 8414 fixes this path exactly — clients construct it themselves and may not follow redirects. ([53e2970723](https://github.com/dropseed/plain/commit/53e2970723))

### Upgrade instructions

- No changes required.

## [0.1.1](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.1) (2026-06-28)

### What's changed

- Documentation: the MCP↔OAuth client handshake walkthrough and the `OAuthResourceServer` composition example moved to [`plain.mcp`](../../plain-mcp/plain/mcp/README.md#oauth-for-mcp-clients)'s README so the integration is documented in one place; this README now cross-links there ([3460d76](https://github.com/dropseed/plain/commit/3460d76137)).

### Upgrade instructions

- No changes required.

## [0.1.0](https://github.com/dropseed/plain/releases/plain-oauthserver@0.1.0) (2026-06-26)

Initial release of `plain.oauthserver` — a public-client OAuth 2.1 authorization server for Plain apps, enough to let an MCP client like Claude's custom connector connect as one of your users.

### What's changed

- Authorization-code grant with mandatory PKCE (S256), refresh-token rotation, and token revocation (RFC 7009).
- Dynamic client registration (RFC 7591) for public clients, authorization-server metadata (RFC 8414), and RFC 8707 audience binding.
- Tokens are stored as SHA-256 hashes; the `ClearExpiredOAuthTokens` chore prunes spent authorization codes and dead tokens.
- A resource-server validator, `validate_access_token`, that composes with `plain.mcp`'s `OAuthResourceServer`.

### Upgrade instructions

- No changes required (first release).
