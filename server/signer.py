"""Short-lived caller tokens that Postgres verifies for itself.

Row-level security used to trust a setting the server wrote, and any session holding the
read role's password could write the same setting and be anyone. Now the server hands the
database a token, ``v1.<kid>.<sub>.<exp>.<tag>``, and ``verify_caller()`` in db/caller.sql
checks the tag with pgcrypto against a key the read role cannot reach. A leaked
``mcp_readonly`` password is then a way to read nothing.

The shape is dotted text rather than a JWT so that a single-quoted function body can take it
apart with ``string_to_array``: no JSON in the hot path, no extension beyond pgcrypto. That
only works if a dot can never appear inside a part, which is why ``kid`` and ``sub`` are
refused here unless they are drawn from ``[A-Za-z0-9_-]``. Every principal name in
principal_map fits, and so do the subs Cognito issues today; Cognito does not promise a format,
so a sub outside that alphabet is refused here and its caller reads nothing rather than
somebody else's rows.

The tag is HMAC-SHA256 over the ASCII bytes of ``v1.<kid>.<sub>.<exp>``, base64url without
padding, so always 43 characters. ``exp`` is Unix seconds. Postgres refuses anything already
expired or more than five minutes ahead, so the 60-second default here is a choice and the
five minutes is the ceiling whatever minted the token.

Standard library only. Ceval imports this server into its own virtualenv and the Lambda's
requirements do not change for it.

**The dev key** is a fixed local-only constant, like the compose and ``mcp_readonly``
passwords: synthetic data on a laptop port. It is defined here and nowhere else. The local
seed writes it into ``caller_auth.caller_keys`` under kid ``dev``; the aws seed never does,
so a token signed with it verifies against nothing deployed. ``dev_token`` also refuses
outright when auth is on, because a deployed server that minted for itself would make the
token exactly as forgeable as the setting it replaced.

Nothing here logs. A token is a credential for as long as it lives.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time

VERSION = "v1"
DEFAULT_TTL = 60

# Postgres refuses an expiry more than this far ahead (db/caller.sql); minting one would only
# produce a token that never verifies.
MAX_TTL = 300

DEV_KID = "dev"
DEV_KEY = b"bizdata-local-dev-caller-key-v1."

_KID = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SUB = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def mint(sub: str, *, key: bytes, kid: str, ttl: int = DEFAULT_TTL, now: int | None = None) -> str:
    """A token for ``sub`` signed with ``key`` under ``kid``, expiring ``ttl`` seconds from now."""
    if not isinstance(sub, str) or not _SUB.fullmatch(sub):
        raise ValueError("sub must be 1 to 128 characters from [A-Za-z0-9_-]")
    if not isinstance(kid, str) or not _KID.fullmatch(kid):
        raise ValueError("kid must be 1 to 32 characters from [A-Za-z0-9_-]")
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("key must be at least 32 bytes")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 0 < ttl <= MAX_TTL:
        raise ValueError(f"ttl must be an integer number of seconds from 1 to {MAX_TTL}")

    exp = int(time.time() if now is None else now) + ttl
    body = f"{VERSION}.{kid}.{sub}.{exp}"
    tag = _b64url(hmac.new(key, body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{tag}"


def dev_token(sub: str) -> str:
    """A token for ``sub`` signed with the local dev key. Refused when auth is on."""
    # Imported here rather than at the top: server.auth needs the MCP SDK, and this module's
    # own imports stay standard library only.
    from server import auth

    if auth.enabled():
        raise RuntimeError("Refusing to mint a dev caller token with BIZDATA_AUTH on.")
    return mint(sub, key=DEV_KEY, kid=DEV_KID)
