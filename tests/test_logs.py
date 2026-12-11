"""AC-13: both log lines say who the call was for, and neither says how they proved it.

The tool-call line is read from toollog's in-process buffer after an in-memory call. The
HTTP request line needs the HTTP stack, so it is driven through Starlette's TestClient with
auth on and a fake token verifier.

The ASGI app is built here rather than imported from server.app, because server.app decides
at import whether auth is on and, when it is, builds a Cognito verifier that fetches a JWKS
over the network. What is built here is the same stack around a verifier that knows two
tokens: the same tools, the same ``streamable_http_app`` arguments, the SDK's own
authentication and RequireAuth middleware, and RequestLogMiddleware outermost, as in
server/app.py. The token and the sub are distinctive strings so that finding either
anywhere in a line is unambiguous.

Round 3 (AC-10) adds a second credential, the signed caller token: forwarded in
``x-bizdata-caller-token`` with auth on, signed by the server with auth off. Neither it nor its
tag may appear in any line. With auth off the token is made inside the server, so the tokens
it binds are recorded by wrapping ``caller.current_token`` and then looked for.
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from conftest import AS_OF, CHECKS, CHECKS_ID, dev_signed, last_line, payload
from server import caller, reqlog, toollog
from server.tools import TOOLS
from warm import envelope

LOG_FIELDS = (
    "run_id", "tool", "arguments", "total_count", "returned_count", "latency_ms",
    "scoring_model_version", "caller_person_id", "caller_kind",
)
RESOURCE = "http://testserver/mcp"


def assert_no_secret(line: dict[str, Any], *secrets: str) -> None:
    text = json.dumps(line)
    for secret in secrets:
        assert secret not in text, f"{secret!r} appears in {text}"


def token_secrets(token: str) -> tuple[str, ...]:
    """A caller token and the parts of it that identify it on their own: the tag, and the
    body the tag signs."""
    body, tag = token.rsplit(".", 1)
    return token, tag, body


@pytest.fixture
def bound_tokens(monkeypatch) -> list[str]:
    """Every non-empty token the server binds while the test runs."""
    seen: list[str] = []
    real = caller.current_token

    def recording() -> str | None:
        token = real()
        if token:
            seen.append(token)
        return token

    monkeypatch.setattr(caller, "current_token", recording)
    return seen


# ----------------------------------------------------------------------------- tool call


def test_tool_call_line_as_service(seeded, tools, bound_tokens):
    """AC-13: the tool-call line carries caller_person_id and caller_kind for a service
    principal, alongside the seven original fields, and not the sub. Round 3 AC-10: nor the
    dev-signed token the server bound, or its tag."""
    toollog.forget()
    payload(tools.call(CHECKS, "list_engagements", as_of_date=AS_OF))
    line = last_line("list_engagements")
    assert set(LOG_FIELDS) <= set(line)
    assert (line["caller_person_id"], line["caller_kind"]) == (CHECKS_ID, "service")
    assert bound_tokens, "no token was bound"
    assert_no_secret(line, CHECKS, *(s for t in bound_tokens for s in token_secrets(t)))


def test_tool_call_line_as_partner(seeded, tools, partners, bound_tokens):
    """AC-13: the same for a partner, whose sub is never written; nor is the token."""
    p = partners[0]
    toollog.forget()
    payload(tools.call(p.sub, "get_time_summary", period_start="2026-08-01", period_end=AS_OF))
    line = last_line("get_time_summary")
    assert (line["caller_person_id"], line["caller_kind"]) == (p.person_id, "person")
    assert bound_tokens, "no token was bound"
    assert_no_secret(line, p.sub, *(s for t in bound_tokens for s in token_secrets(t)))


# ------------------------------------------------------------------------------- request


class FakeVerifier:
    """Accepts exactly the tokens it was given, each as its subject."""

    def __init__(self, tokens: dict[str, str]) -> None:
        self.tokens = tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        subject = self.tokens.get(token)
        if subject is None:
            return None
        return AccessToken(token=token, client_id="test-client", scopes=[], subject=subject)


def auth_app(verifier: FakeVerifier) -> Any:
    server = MCPServer(
        "bizdata-test",
        auth=AuthSettings(issuer_url="http://testserver", resource_server_url=RESOURCE),
        token_verifier=verifier,
    )
    for tool in TOOLS:
        server.add_tool(tool)
    return reqlog.RequestLogMiddleware(
        server.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
    )


TOKEN = "tok-ac13-do-not-log"
SUB = "sub-ac13-do-not-log"


@pytest.fixture
def http(monkeypatch):
    """A client for the auth-on stack with the request log captured, and the verifier, so
    a test can change which subject TOKEN stands for."""
    monkeypatch.setenv("BIZDATA_AUTH", "1")
    # Set and ignored, as it would be on a misconfigured deployment.
    monkeypatch.setenv("BIZDATA_DEV_PRINCIPAL", CHECKS)
    stream = io.StringIO()
    monkeypatch.setattr(reqlog, "_stream", stream)
    verifier = FakeVerifier({TOKEN: SUB})

    def post(method: str, params: dict[str, Any] | None = None, bearer: str | None = None,
             forwarded: str | None = None):
        body, headers = envelope(method, params)
        if bearer is not None:
            headers["authorization"] = f"Bearer {bearer}"
        if forwarded is not None:
            headers[caller.FORWARDED_TOKEN_HEADER] = forwarded
        response = client.post("/mcp", json=body, headers=headers)
        lines = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
        return response, lines[-1] if lines else None

    with TestClient(auth_app(verifier)) as client:
        yield post, verifier


def test_request_line_carries_the_caller(seeded, http, partners):
    """AC-13: with auth on, a tools/call over HTTP writes a request line and a tool-call
    line that both carry the partner's person id and kind, and neither carries the bearer
    token or the sub. Round 3 AC-9, AC-10: the caller comes from the forwarded caller token
    for the JWT's own sub, and neither line carries it, its tag or the body it signs. The
    dev principal set alongside is ignored."""
    post, verifier = http
    p, token = partners[0], TOKEN
    verifier.tokens[token] = p.sub
    forwarded = dev_signed(p.sub)
    toollog.forget()
    response, line = post(
        "tools/call",
        {"name": "list_engagements", "arguments": {"as_of_date": AS_OF, "limit": 100}},
        bearer=token,
        forwarded=forwarded,
    )
    assert response.status_code == 200, response.text
    structured = response.json()["result"]["structuredContent"]
    got = {e["engagement_id"] for e in structured["engagements"]}
    assert got and got <= p.engagements

    assert line["event"] == "http_request" and line["status"] == 200
    assert line["authenticated"] is True
    assert (line["caller_person_id"], line["caller_kind"]) == (p.person_id, "person")
    assert_no_secret(line, token, p.sub, *token_secrets(forwarded))

    tool_line = last_line("list_engagements")
    assert (tool_line["caller_person_id"], tool_line["caller_kind"]) == (p.person_id, "person")
    assert_no_secret(tool_line, token, p.sub, *token_secrets(forwarded))


def test_forwarded_token_for_another_sub_is_no_caller(seeded, http, partners):
    """AC-9, AC-10: over HTTP with auth on, a forwarded caller token whose subject is not
    the JWT's sub binds nothing, so the partner's own JWT with another partner's (or the
    dev principal's) caller token sees no engagements; and a request with a JWT and no
    forwarded token has no caller. No line carries either token."""
    post, verifier = http
    p, other = partners
    verifier.tokens[TOKEN] = p.sub
    arguments = {"name": "list_engagements", "arguments": {"as_of_date": AS_OF, "limit": 100}}

    for forwarded in (dev_signed(other.sub), dev_signed(CHECKS), None):
        toollog.forget()
        response, line = post("tools/call", arguments, bearer=TOKEN, forwarded=forwarded)
        assert response.status_code == 200, response.text
        structured = response.json()["result"]["structuredContent"]
        assert structured["engagements"] == [] and structured["total_count"] == 0, forwarded
        assert (line["caller_person_id"], line["caller_kind"]) == (None, None)

        tool_line = last_line("list_engagements")
        assert (tool_line["caller_person_id"], tool_line["caller_kind"]) == (None, None)
        if forwarded is not None:
            assert_no_secret(line, *token_secrets(forwarded))
            assert_no_secret(tool_line, *token_secrets(forwarded))


def test_rejected_request_line_has_no_caller(http):
    """AC-13: a request turned away at the token check reaches no query, so its line
    records no caller; an unknown token is not logged either, and nor is a caller token
    forwarded with it."""
    post, _ = http
    forwarded = dev_signed(SUB)
    for bearer in (None, "tok-ac13-unknown"):
        response, line = post("tools/list", bearer=bearer, forwarded=forwarded)
        assert response.status_code == 401
        assert line["status"] == 401
        assert line["authenticated"] is (bearer is not None)
        assert (line["caller_person_id"], line["caller_kind"]) == (None, None)
        assert_no_secret(line, SUB, *token_secrets(forwarded))
        if bearer:
            assert_no_secret(line, bearer)


def test_request_line_without_a_query_has_no_caller(http):
    """AC-13: an authenticated request that runs no query (tools/list) has the two
    fields, null, rather than a caller it never resolved."""
    post, _ = http
    response, line = post("tools/list", bearer=TOKEN)
    assert response.status_code == 200, response.text
    assert line["authenticated"] is True
    assert {"caller_person_id", "caller_kind"} <= set(line)
    assert (line["caller_person_id"], line["caller_kind"]) == (None, None)
    assert_no_secret(line, TOKEN, SUB)
