"""Resource-server side: validate access tokens issued by this server.

Kept separate from the authorization-server views so a resource server (e.g. a
`plain.mcp` endpoint) can validate tokens without importing the view layer.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import AccessToken


def validate_access_token(token: str, *, resource: str) -> AccessToken | None:
    """Return the live `AccessToken` for a bearer value, or `None`.

    `None` covers unknown, expired, and revoked tokens, and tokens bound to a
    different resource (RFC 8707). `resource` is the URL of the endpoint
    checking the token, and the token must have been issued for exactly that
    URL. The MCP spec requires this audience check: without it, a token issued
    for one server would work at every other server that trusts this one.
    """
    from .models import AccessToken, _hash_token

    try:
        access_token = AccessToken.query.join("user").get(token_hash=_hash_token(token))
    except AccessToken.DoesNotExist:
        return None

    if not access_token.is_valid():
        return None
    if access_token.resource != resource:
        return None
    return access_token
