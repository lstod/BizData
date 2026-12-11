"""Who is asking, and what the database decided they are.

Row-level security in Postgres does the scoping; this module only answers the question it
needs answered, which is the signed caller token to hand the database. The answer never
comes from a tool argument. No tool schema has a caller, person or principal parameter, and
none may gain one: a scope the caller can name is a scope the caller can widen.

**Where the subject comes from.** With auth on, the verified token's ``sub``, read from the
contextvar the SDK's ``AuthContextMiddleware`` sets for the request. With auth off,
``BIZDATA_DEV_PRINCIPAL``, so a laptop, the harnesses and Ceval resolve through exactly the
same ``principal_map`` path a token does. With auth on the variable is ignored outright: a
deployed server that honoured it would let whoever sets the Lambda's environment be anyone.
Neither present means no caller, and no caller means zero rows, never the firm.

**Where the token comes from.** Postgres verifies a signed token (server/signer.py,
db/caller.sql) rather than trusting a setting, so the subject has to arrive signed. With auth
off the server signs it itself, with the local dev key, which only a local seed installs.
With auth on it never signs: the token is the one the API Gateway authorizer minted and
forwarded in ``x-bizdata-caller-token``, captured per request by ``RequestLogMiddleware``,
and it is bound only when its subject is the verified Cognito token's ``sub``. A token lifted
from some other request is then useless without that request's JWT too, and a request with
no forwarded token has no caller. The token sits in a context variable of its own, never in
the holders below, because those are what the log lines are built from.

**What gets recorded.** The token is verified and resolved to a person inside the same
statement that sets ``app.caller_token`` (see server/db.py), and what that statement
returned is written into whichever holders are active: one per HTTP request, created by
``RequestLogMiddleware``, and one per tool call, created by ``toollog.logged``. Two, because
a request log line and a tool-call line are emitted at different moments by different code,
and each should report the caller it actually saw. The holders carry the resolved person id
and kind and nothing else. The sub stays out deliberately: it is a Cognito user id, which is
a stable personal identifier, and the person id says everything the log needs without it.
The token stays out for the reason any credential does.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from server import auth, signer

DEV_PRINCIPAL_ENV = "BIZDATA_DEV_PRINCIPAL"

# Set by API Gateway from the authorizer's context with an `overwrite:` parameter mapping, so
# a copy the client sent is replaced before it reaches the Lambda.
FORWARDED_TOKEN_HEADER = "x-bizdata-caller-token"

# The one kind principal_map gives firm-wide access to, for the two firm-level tools.
FIRM_WIDE_KIND = "service"

logger = logging.getLogger("bizdata.caller")

# Mutable dicts rather than values, because the code that fills them runs in a copied
# context: MCPServer runs sync tool handlers on anyio worker threads, and a ContextVar.set
# there is invisible to the middleware that is waiting to log the request. A dict set before
# the copy is shared by reference, so writing into it is visible on both sides.
_request: ContextVar[dict[str, Any] | None] = ContextVar("bizdata_caller_request", default=None)
_call: ContextVar[dict[str, Any] | None] = ContextVar("bizdata_caller_call", default=None)

# A plain value rather than a holder: only the middleware writes it, before the request's
# context is copied, so every copy sees it. Kept apart from the holders above so that no
# log line built from them can ever carry it.
_forwarded: ContextVar[str | None] = ContextVar("bizdata_caller_forwarded_token", default=None)

_warned_dev_principal = False


def _blank() -> dict[str, Any]:
    return {"caller_person_id": None, "caller_kind": None}


def current_sub() -> str | None:
    """The subject this call is for, or None for no caller."""
    if auth.enabled():
        from mcp.server.auth.middleware.auth_context import get_access_token

        token = get_access_token()
        return (token.subject or None) if token is not None else None
    return os.environ.get(DEV_PRINCIPAL_ENV) or None


def _token_sub(token: str) -> str | None:
    parts = token.split(".")
    return parts[2] if len(parts) == 5 else None


def current_token() -> str | None:
    """The signed caller token to bind for this call, or None for no caller.

    Auth off: a dev-signed token for ``BIZDATA_DEV_PRINCIPAL``. A principal the signer will
    not sign (a character outside its alphabet) is no caller, the same answer an unknown
    one gets from the database. Auth on: the forwarded token, only when its subject is the
    verified Cognito ``sub``; never one minted here.
    """
    sub = current_sub()
    if sub is None:
        return None
    if auth.enabled():
        forwarded = _forwarded.get()
        if forwarded and _token_sub(forwarded) == sub:
            return forwarded
        return None
    try:
        return signer.dev_token(sub)
    except ValueError:
        return None


def warn_if_dev_principal_ignored() -> None:
    """Say once that BIZDATA_DEV_PRINCIPAL is set and doing nothing.

    Silently ignoring it would leave somebody wondering why their dev principal sees
    nothing behind a token; honouring it is not an option.
    """
    global _warned_dev_principal
    if _warned_dev_principal or not auth.enabled() or not os.environ.get(DEV_PRINCIPAL_ENV):
        return
    _warned_dev_principal = True
    logger.warning(
        "%s is set but BIZDATA_AUTH is on, so it is ignored: the caller comes from the token.",
        DEV_PRINCIPAL_ENV,
    )


@contextmanager
def request_scope() -> Iterator[dict[str, Any]]:
    """A fresh caller holder for one HTTP request. Yields it for the request log line."""
    holder = _blank()
    token = _request.set(holder)
    try:
        yield holder
    finally:
        _request.reset(token)


@contextmanager
def forwarded_token_scope(value: str | None) -> Iterator[None]:
    """Hold the authorizer's forwarded token for one HTTP request.

    Only with auth on. With auth off nothing forwards a token and the server signs its own,
    so a header a client sent to a laptop server is dropped here rather than kept around.
    """
    token = _forwarded.set((value or None) if auth.enabled() else None)
    try:
        yield
    finally:
        _forwarded.reset(token)


@contextmanager
def call_scope() -> Iterator[dict[str, Any]]:
    """A fresh caller holder for one tool call. Yields it for the tool-call log line."""
    holder = _blank()
    token = _call.set(holder)
    try:
        yield holder
    finally:
        _call.reset(token)


def record(person_id: int | None, kind: str | None) -> None:
    """Write what the database resolved into every active holder. Last write wins."""
    for var in (_request, _call):
        holder = var.get()
        if holder is not None:
            holder["caller_person_id"] = person_id
            holder["caller_kind"] = kind


def require_firm_wide(tool: str) -> None:
    """Refuse unless the caller is a service principal. Called first by firm-level tools.

    publish_pack and get_run_ledger fingerprint and archive the whole period, so a partner
    scoped to their own engagements would get a digest of their slice recorded as the
    firm's, and the next run would compare against it. Resolved in a transaction of its own
    rather than by inspecting the sub here, so a name the database does not know is refused
    for the same reason an unmapped token is.

    ValueError because that is what every tool raises for a request it will not serve; the
    SDK returns it as a tool error and toollog.logged records it, with the caller this
    resolution has just written into the call's holder.
    """
    from server import db

    _person_id, kind = db.resolve_caller()
    if kind != FIRM_WIDE_KIND:
        raise ValueError(f"{tool} is a firm-level operation and this caller does not have firm-wide access")
