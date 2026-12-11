"""AC-11, and round 3's AC-9: where the caller comes from.

With auth on the subject is the verified token's ``sub`` and nothing else; BIZDATA_DEV_PRINCIPAL
is ignored, because a deployed server that honoured it would let whoever sets the Lambda's
environment be anyone. With auth off it is the dev principal, or nobody.

Since round 3 what the server binds is a signed caller token rather than the subject. With
auth off it signs one itself with the local dev key. With auth on it never signs: it binds
the token the authorizer forwarded in ``x-bizdata-caller-token``, and only when that token's
subject is the verified Cognito ``sub``. A missing, mismatched or unparseable forwarded token
binds nothing, so a token lifted from another request is useless without that request's JWT.

The Cognito token is supplied by patching ``get_access_token``, the SDK function
server/caller.py reads, because the in-memory Client(mcp) path has no HTTP layer to put one
on; the forwarded token is held with ``caller.forwarded_token_scope``, which is what
RequestLogMiddleware calls with the header. The forwarded tokens here are signed with the dev
key, standing in for the authorizer's key, because that is the key the local seed makes live.
The real middleware chain with both headers is test_logs.py's ASGI test.
"""

from __future__ import annotations

import logging

import pytest
from mcp.server.auth.middleware import auth_context
from mcp.server.auth.provider import AccessToken

from conftest import AS_OF, CHECKS, CHECKS_ID, dev_signed, payload, sign
from server import caller, db, signer


def _token(subject: str | None) -> AccessToken:
    return AccessToken(token="test-token", client_id="test-client", scopes=[], subject=subject)


@pytest.fixture
def auth_on(monkeypatch):
    """Auth on, a dev principal set that must be ignored, no Cognito token until a test
    supplies one, and a signer that fails the test if the server tries to mint."""
    monkeypatch.setenv("BIZDATA_AUTH", "1")
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    monkeypatch.setattr(auth_context, "get_access_token", lambda: None)

    def never(*args, **kwargs):
        raise AssertionError("the server minted a caller token with auth on")

    monkeypatch.setattr(signer, "mint", never)
    monkeypatch.setattr(signer, "dev_token", never)

    def with_token(subject: str | None) -> None:
        monkeypatch.setattr(auth_context, "get_access_token", lambda: _token(subject))

    return with_token


def _authorizer_token(sub: str) -> str:
    """What the authorizer would forward for ``sub``. conftest holds its own reference to
    the signer, so the fixture's patch catches only the server's calls."""
    return dev_signed(sub)


# ------------------------------------------------------------------------------ auth off


def test_auth_off_without_dev_principal_is_no_caller():
    """AC-11: auth off and no dev setting: the caller is none, and so is the token."""
    assert caller.current_sub() is None
    assert caller.current_token() is None


def test_auth_off_with_dev_principal(monkeypatch):
    """AC-11: auth off: the caller is BIZDATA_DEV_PRINCIPAL, and an empty one is none."""
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    assert caller.current_sub() == CHECKS
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, "")
    assert caller.current_sub() is None
    assert caller.current_token() is None


def test_auth_off_binds_a_dev_signed_token(monkeypatch):
    """AC-9: auth off, the bound token is the dev key's signature over the dev principal,
    under kid dev, in the Format's shape."""
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
    token = caller.current_token()
    version, kid, sub, exp, tag = token.split(".")
    assert (version, kid, sub) == ("v1", signer.DEV_KID, CHECKS)
    assert exp.isdigit() and len(tag) == 43
    assert token == sign(token.rsplit(".", 1)[0])


def test_auth_off_ignores_a_forwarded_header(monkeypatch):
    """AC-9: with auth off nothing forwards a token, so a header a client sent to a laptop
    server is dropped: the server binds its own dev token, or nothing."""
    forwarded = dev_signed("person-1")
    with caller.forwarded_token_scope(forwarded):
        assert caller.current_token() is None
        monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, CHECKS)
        token = caller.current_token()
    assert token != forwarded and token.split(".")[2] == CHECKS


def test_auth_off_principal_the_signer_refuses_is_no_caller(seeded, monkeypatch):
    """AC-9: a dev principal outside the signer's alphabet is no caller, not an error."""
    monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, "person.1")
    assert caller.current_token() is None
    assert db.resolve_caller() == (None, None)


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
    """AC-11, AC-9: with auth on and no Cognito token, the dev principal does not stand in,
    even with a forwarded token for it."""
    assert caller.current_sub() is None
    with caller.forwarded_token_scope(_authorizer_token(CHECKS)):
        assert caller.current_token() is None


def test_auth_on_token_without_subject(auth_on):
    """AC-11: a token with no subject is no caller."""
    auth_on(None)
    assert caller.current_sub() is None
    auth_on("")
    assert caller.current_sub() is None


def test_auth_on_binds_the_forwarded_token_only_for_its_own_sub(auth_on):
    """AC-9: the forwarded token is bound exactly when its subject is the verified sub. A
    missing one, one for another subject (including the dev principal), and ones that do
    not parse bind nothing; the server never mints (the fixture fails any attempt)."""
    auth_on("person-1")
    mine = _authorizer_token("person-1")

    with caller.forwarded_token_scope(mine):
        assert caller.current_token() == mine

    assert caller.current_token() is None
    for forwarded in (
        None,
        "",
        _authorizer_token("person-9"),
        _authorizer_token(CHECKS),
        "garbage",
        "v1.dev.person-1",
        mine + ".extra",
        mine.replace(".", "-"),
    ):
        with caller.forwarded_token_scope(forwarded):
            assert caller.current_token() is None, forwarded


def test_auth_on_resolution_and_tool(seeded, auth_on, partners, tools):
    """AC-11, AC-9: with auth on, a partner's JWT with the authorizer's token for the same
    subject resolves to that partner in the database and scopes a tool call to their
    engagements, while the dev principal (the firm-wide bizdata-checks) is set and ignored.
    The other partner's token forwarded alongside the first partner's JWT resolves no one."""
    p, other = partners
    auth_on(p.sub)
    with caller.forwarded_token_scope(_authorizer_token(p.sub)):
        assert db.resolve_caller() == (p.person_id, "person")
        body = payload(tools.call_as_configured("list_engagements", as_of_date=AS_OF, limit=100))
    got = {e["engagement_id"] for e in body["engagements"]}
    assert got and got <= p.engagements

    with caller.forwarded_token_scope(_authorizer_token(other.sub)):
        assert db.resolve_caller() == (None, None)
        body = payload(tools.call_as_configured("list_engagements", as_of_date=AS_OF, limit=100))
    assert body["engagements"] == [] and body["total_count"] == 0

    assert db.resolve_caller() == (None, None)
    auth_on(None)
    with caller.forwarded_token_scope(_authorizer_token(p.sub)):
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
