"""Run the MCP conformance suite's authorization-server scenarios, unattended.

The suite's `authorization-code-grant` scenario prints an authorize URL and
waits for someone to log in and approve in a browser. This script plays that
browser: it logs a user in by creating a session directly, approves on the
consent screen, and follows the page back to the suite's callback.

Run it from a Plain app that has plain.oauthserver mounted and a dev server
(or tunnel) running, with an existing user's email:

    cd example
    uv run python ../plain-oauthserver/tests/conformance/mcp_conformance.py \\
        --issuer https://plain-example.plaintunnel.com \\
        --resource https://plain-example.plaintunnel.com/mcp-oauth \\
        --email you@example.com

`--client-id` defaults to Claude Code's hosted metadata document, so the run
exercises the metadata-document fetch too. Pass `--client-id dcr` to register
a client dynamically first, or any registered client_id. The client has to
allow `http://127.0.0.1:<port>/callback`.
"""

import argparse
import html
import re
import subprocess
import sys
from html.parser import HTMLParser

import httpx
import plain.runtime

CONFORMANCE_PACKAGE = "@modelcontextprotocol/conformance@0.2.0-alpha.12"
CLAUDE_CODE_CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"


class HiddenInputs(HTMLParser):
    """Collects the consent form's hidden inputs."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "input" and attributes.get("type") == "hidden":
            self.fields[attributes["name"] or ""] = attributes.get("value") or ""


def session_cookie_for(email: str) -> tuple[str, str]:
    """Log the user in by creating a session, returning (cookie name, value)."""
    plain.runtime.setup()

    # plain.oauthserver's foreign keys point at users.User, so the app has one.
    from app.users.models import User
    from plain.auth.testing import login_client
    from plain.runtime import settings
    from plain.testing import Client

    user = User.query.get(User.email.equals(email))
    client = Client()
    login_client(client, user)
    name = settings.SESSION_COOKIE_NAME
    return name, client.cookies[name].value


def register_client(issuer: str, port: int) -> str:
    response = httpx.post(
        issuer + "/oauth/register",
        json={
            "client_name": "MCP conformance",
            "redirect_uris": [f"http://127.0.0.1:{port}/callback"],
        },
    )
    response.raise_for_status()
    return response.json()["client_id"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--client-id", default=CLAUDE_CODE_CLIENT_ID)
    parser.add_argument("--port", type=int, default=3000)
    args = parser.parse_args()

    issuer = args.issuer.rstrip("/")
    client_id = args.client_id
    if client_id == "dcr":
        client_id = register_client(issuer, args.port)
        print(f"Registered client {client_id}")

    cookie_name, session_key = session_cookie_for(args.email)

    command = [
        "npx",
        "-y",
        CONFORMANCE_PACKAGE,
        "authorization",
        "--url",
        issuer,
        "--client-id",
        client_id,
        "--resource",
        args.resource,
        "-p",
        str(args.port),
    ]
    suite = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    assert suite.stdout is not None

    authorize_url = None
    for line in suite.stdout:
        print(line, end="")
        match = re.search(r"(https://\S*/authorize\?\S+)", line)
        if match:
            authorize_url = match.group(1)
            break
    if authorize_url is None:
        return suite.wait() or 1

    browser = httpx.Client(cookies={cookie_name: session_key}, timeout=20)
    consent = browser.get(authorize_url)
    form = HiddenInputs()
    form.feed(consent.text)
    if not form.fields:
        print(consent.text, file=sys.stderr)
        suite.kill()
        return 1

    # Plain's CSRF check wants a same-origin browser request.
    decision = browser.post(
        authorize_url.split("?", 1)[0],
        data={**form.fields, "action": "approve"},
        headers={"Origin": issuer, "Sec-Fetch-Site": "same-origin"},
    )
    link = re.search(r'<a href="([^"]+)"', decision.text)
    if link is None:
        print(decision.text, file=sys.stderr)
        suite.kill()
        return 1
    httpx.get(html.unescape(link.group(1)), timeout=20)

    print(suite.stdout.read(), end="")
    return suite.wait()


if __name__ == "__main__":
    sys.exit(main())
