"""AC-11: where the caller comes from.

With auth on it is the verified token's subject and nothing else; BIZDATA_DEV_PRINCIPAL is
ignored, because a deployed server that honoured it would let whoever sets the Lambda's
environment be anyone. With auth off it is the dev principal, or nobody.

The token is supplied by patching ``get_access_token``, the SDK function server/caller.py
reads, because the in-memory Client(mcp) path has no HTTP layer to put a token on. The real
middleware chain with a token is test_logs.py's ASGI test.
"""

from __future__ import annotations

import logging

import pytest
from mcp.server.auth.middleware import auth_context
from mcp.server.auth.provider import AccessToken

from conftest import AS_OF, CHECKS, CHECKS_ID, payload
from server import caller, db


def _token(subject: str | None) -> AccessToken:
    return AccessToken(token="test-token", client_id="test-client", scopes=[], subject=subject)


@pytest.fixture
def auth_on(monkeypatch):
    """Auth on, a dev principal set that must be ignored, and no token until a test
    supplies one."""
    monkeypatch.setenv("BIZDATA_AUTH", "1")
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    monkeypatch.setattr(auth_context, "get_access_token", lambda: None)

    def with_token(subject: str | None) -> None:
        monkeypatch.setattr(auth_context, "get_access_token", lambda: _token(subject))

    return with_token


# ------------------------------------------------------------------------------ auth off


def test_auth_off_without_dev_principal_is_no_caller():
    """AC-11: auth off and no dev setting: the caller is none."""
    assert caller.current_sub() is None


def test_auth_off_with_dev_principal(monkeypatch):
    """AC-11: auth off: the caller is BIZDATA_DEV_PRINCIPAL, and an empty one is none."""
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    assert caller.current_sub() == CHECKS
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, "")
    assert caller.current_sub() is None


def test_auth_off_resolution(seeded, monkeypatch):
    """AC-11: what the database resolves for each auth-off case."""
    assert db.resolve_caller() == (None, None)
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    assert db.resolve_caller() == (CHECKS_ID, "service")


# ------------------------------------------------------------------------------- auth on


def test_auth_on_reads_the_token_subject(auth_on):
    """AC-11: with auth on the caller is the token's subject, not the dev principal."""
    auth_on("person-1")
    assert caller.current_sub() == "person-1"


def test_auth_on_without_token_ignores_dev_principal(auth_on):
    """AC-11: with auth on and no token, the dev principal does not stand in."""
    assert caller.current_sub() is None


def test_auth_on_token_without_subject(auth_on):
    """AC-11: a token with no subject is no caller."""
    auth_on(None)
    assert caller.current_sub() is None
    auth_on("")
    assert caller.current_sub() is None


def test_auth_on_resolution_and_tool(seeded, auth_on, partners, tools):
    """AC-11: with auth on, a partner's token resolves to that partner in the database and
    scopes a tool call to their engagements, while the dev principal (the firm-wide
    bizdata-checks) is set and ignored."""
    p = partners[0]
    auth_on(p.sub)
    assert db.resolve_caller() == (p.person_id, "person")

    body = payload(tools.call_as_configured("list_engagements", as_of_date=AS_OF, limit=100))
    got = {e["engagement_id"] for e in body["engagements"]}
    assert got and got <= p.engagements

    auth_on(None)
    assert db.resolve_caller() == (None, None)


def test_dev_principal_warning_is_logged_once(monkeypatch, caplog):
    """AC-11: a dev principal set while auth is on is reported, once."""
    monkeypatch.setattr(caller, "_warned_dev_principal", False)
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)

    with caplog.at_level(logging.WARNING, logger="bizdata.caller"):
        caller.warn_if_dev_principal_ignored()
    assert not caplog.records, "warned with auth off"

    monkeypatch.setenv("BIZDATA_AUTH", "1")
    with caplog.at_level(logging.WARNING, logger="bizdata.caller"):
        caller.warn_if_dev_principal_ignored()
        caller.warn_if_dev_principal_ignored()
    warnings = [r for r in caplog.records if caller.DEV_PRINCIPAL_ENV in r.getMessage()]
    assert len(warnings) == 1
