"""Shared fixtures for the scoping tests.

The suite runs against the local Postgres on 5433, seeded once per session with seed 42 as
the owner, and reads the way the server reads: as ``mcp_readonly`` through the read DSN, with
the caller bound through ``BIZDATA_DEV_PRINCIPAL``. The owner connection is for the things
only the owner can see whole: the access rows the assertions are measured against, the
catalog, and the caller keys the token tests add and take away again.

Raw SQL gets its caller the way server/db.py gives one: ``app.caller_token`` set
transaction-locally to a token signed with the local dev key, which the local seed installs.
The bare person-id setting the policies used to read is written only by test_caller_token.py,
which proves it is ignored.

Tools run through ``Client(mcp)`` in memory, as scripts/check_tools.py drives them, with
``asyncio.run`` inside an ordinary test function rather than an async plugin. Each test
starts with no caller and auth off, so a principal is always something a test chose.

Which partners to compare is read from ``engagement_access`` rather than written down, so
a change to the generator's staffing moves the tests with it instead of quietly testing
people who no longer lead anything.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# Before server.app is imported: it builds its auth stack at import from BIZDATA_AUTH, and
# with auth on it wants a Cognito pool. A shell with the deployment's exports evaluated
# would also point the backend at Aurora. Neither belongs in a local test run.
for _name in ("BIZDATA_AUTH", "BIZDATA_DB_BACKEND", "BIZDATA_DEV_PRINCIPAL"):
    os.environ.pop(_name, None)
# libpq reads PGOPTIONS on every connect, so an exported `-c app.caller_token=...` would hand
# every mcp_readonly session a caller and the no-caller tests would pass against the wrong thing.
os.environ.pop("PGOPTIONS", None)

import psycopg  # noqa: E402
from mcp import Client  # noqa: E402

from check_tools import anchors_for, reseed  # noqa: E402
from server import caller, db, signer, toollog  # noqa: E402
from server.app import mcp  # noqa: E402
from server.tools import READ_TOOLS  # noqa: E402
from server.tools.get_time_summary import GROUPINGS  # noqa: E402

SEED = 42
PERIOD = "2026-08"
AS_OF = "2026-08-31"
PERIOD_START = "2026-08-01"
FIXTURE_SEEDS = (42, 43, *range(9001, 9016))

OWNER_DSN = os.environ.get("BIZDATA_DSN", db.DEFAULT_DSN)
READ_DSN = os.environ.get("BIZDATA_READ_DSN", db.READ_DSN)

CHECKS = "bizdata-checks"
CHECKS_ID = -2
CEVAL = "ceval-reviewer"
CEVAL_ID = -1

# The tables row-level security scopes, and the ones it deliberately leaves readable.
SCOPED_TABLES = (
    "clients", "people", "engagements", "sow_line_items", "time_entries", "invoices",
    "engagement_access",
)
UNSCOPED_TABLES = ("scoring_model", "scoring_weights", "scoring_bands", "principal_map")
VIEWS = (
    "portfolio_coverage_v1", "engagement_burn_v1", "engagement_financials_v1",
    "engagement_health_components_v1", "engagement_health_v1",
    "portfolio_summary_v1", "portfolio_client_summary_v1",
)
ENGAGEMENT_VIEWS = (
    "engagement_burn_v1", "engagement_financials_v1",
    "engagement_health_components_v1", "engagement_health_v1",
)
DEFINER_FUNCTIONS = ("firm_coverage_weeks", "client_payment_days")

# The tests read toollog's buffer, which is independent of its handlers. Printing every
# line to stdout as well only buries a failure's own output.
toollog.logger.handlers.clear()
toollog.logger.addHandler(logging.NullHandler())
toollog.logger.propagate = False


@pytest.fixture(autouse=True)
def no_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with no caller, auth off, and a backend built from the environment
    it sets, so nothing one test chose leaks into the next."""
    for name in ("BIZDATA_AUTH", "BIZDATA_DB_BACKEND", "BIZDATA_DEV_PRINCIPAL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(db, "_backend", None)


@pytest.fixture(scope="session")
def seeded() -> int:
    """Seed 42, loaded once per session as the owner, through the harnesses' own reseed."""
    reseed(SEED, OWNER_DSN)
    return SEED


@pytest.fixture(scope="session")
def anchors() -> dict[str, Any]:
    return anchors_for(SEED)


@pytest.fixture
def owner_conn(seeded: int) -> Iterator[psycopg.Connection]:
    """The owner, which is a superuser locally and so reads past every policy."""
    with psycopg.connect(OWNER_DSN, autocommit=True) as conn:
        yield conn


@pytest.fixture
def ro_conn(seeded: int) -> Iterator[psycopg.Connection]:
    """mcp_readonly, the role the server reads as. Autocommit, so a caller exists only
    inside an explicit ``as_caller`` transaction."""
    with psycopg.connect(READ_DSN, autocommit=True) as conn:
        conn.execute("set jit = off")
        yield conn


# Held here so that a test which patches the server's signer to prove it is never called can
# still mint the token an authorizer would have forwarded.
_mint = signer.mint


def dev_signed(sub: str, **kwargs: Any) -> str:
    """A token for ``sub`` signed with the local dev key, as the server signs one with auth
    off. Minted directly rather than through ``signer.dev_token`` so that a test with auth on
    can still stand in for the authorizer."""
    return _mint(sub, key=signer.DEV_KEY, kid=signer.DEV_KID, **kwargs)


def sign(body: str, key: bytes = signer.DEV_KEY) -> str:
    """``body`` with an HMAC-SHA256 tag appended, whatever the body says. For tokens the
    signer would refuse to mint but whose tag is nonetheless right."""
    tag = hmac.new(key, body.encode("utf-8"), hashlib.sha256).digest()
    return f"{body}.{base64.urlsafe_b64encode(tag).rstrip(b'=').decode('ascii')}"


def token_for(conn: psycopg.Connection, who: int | str | None) -> str:
    """The token ``as_caller`` sets: '' for no caller, a dev-signed token for a sub, or for a
    person id the sub principal_map gives it. principal_map is unscoped, so the read role
    can look it up on its own connection."""
    if who is None:
        return ""
    if isinstance(who, str):
        return dev_signed(who)
    sub = scalar(conn, "select sub from principal_map where person_id = %s", (who,))
    assert sub is not None, f"no principal for person {who}"
    return dev_signed(sub)


@contextmanager
def as_caller(conn: psycopg.Connection, who: int | str | None) -> Iterator[psycopg.Connection]:
    """One transaction with ``app.caller_token`` set the way server/db.py sets it, for a
    person id, a sub, or no one."""
    with conn.transaction():
        conn.execute("select set_config('app.caller_token', %s, true)", (token_for(conn, who),))
        yield conn


@contextmanager
def with_token(conn: psycopg.Connection, token: str) -> Iterator[psycopg.Connection]:
    """One transaction with ``app.caller_token`` set to exactly ``token``."""
    with conn.transaction():
        conn.execute("select set_config('app.caller_token', %s, true)", (token,))
        yield conn


@contextmanager
def caller_key(
    owner: psycopg.Connection, kid: str, secret: bytes, *, not_before: str = "-infinity",
    not_after: str | None = None,
) -> Iterator[bytes]:
    """A caller key inserted as the owner for one test and deleted after, pass or fail.

    The bounds are SQL timestamptz expressions, so ``now() - interval '1 minute'`` works."""
    owner.execute(
        f"insert into caller_auth.caller_keys (kid, secret, not_before, not_after) "
        f"values (%s, %s, {_ts(not_before)}, {_ts(not_after)})",
        (kid, secret),
    )
    try:
        yield secret
    finally:
        owner.execute("delete from caller_auth.caller_keys where kid = %s", (kid,))


def _ts(expression: str | None) -> str:
    if expression is None:
        return "null"
    if expression in ("-infinity", "infinity"):
        return f"'{expression}'::timestamptz"
    return expression


def scalar(conn: psycopg.Connection, sql: str, params: Any = None) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def column(conn: psycopg.Connection, sql: str, params: Any = None) -> list[Any]:
    return [r[0] for r in conn.execute(sql, params).fetchall()]


# ------------------------------------------------------------------------------- access


def access_sets(conn: psycopg.Connection) -> dict[int, frozenset[int]]:
    """Every principal's engagements, read as the owner."""
    sets: dict[int, set[int]] = {}
    for person_id, engagement_id in conn.execute(
        "select person_id, engagement_id from engagement_access"
    ).fetchall():
        sets.setdefault(person_id, set()).add(engagement_id)
    return {k: frozenset(v) for k, v in sets.items()}


@dataclass(frozen=True)
class Partner:
    person_id: int
    engagements: frozenset[int]
    leads: frozenset[int]

    @property
    def sub(self) -> str:
        return f"person-{self.person_id}"


def pick_partners(conn: psycopg.Connection, count: int = 2) -> list[Partner]:
    """The first partners, by id, who lead at least one engagement and share none.

    Disjoint because AC-7 asserts the two see disjoint sets, and that is only a statement
    about scoping when their access rows are disjoint to begin with.
    """
    rows = conn.execute(
        """
        select a.person_id,
               array_agg(a.engagement_id order by a.engagement_id),
               array_agg(a.engagement_id order by a.engagement_id) filter (where a.role = 'lead')
        from engagement_access a
        join people p on p.id = a.person_id
        where p.role = 'partner'
        group by a.person_id
        having bool_or(a.role = 'lead')
        order by a.person_id
        """
    ).fetchall()
    chosen: list[Partner] = []
    for person_id, engagements, leads in rows:
        candidate = Partner(person_id, frozenset(engagements), frozenset(leads))
        if all(not (candidate.engagements & p.engagements) for p in chosen):
            chosen.append(candidate)
        if len(chosen) == count:
            return chosen
    raise AssertionError(f"fewer than {count} partners with disjoint engagements lead anything")


@pytest.fixture
def partners(owner_conn: psycopg.Connection) -> list[Partner]:
    return pick_partners(owner_conn)


# -------------------------------------------------------------------------------- tools


class Tools:
    """Tool calls through ``Client(mcp)`` as a chosen principal, or as no one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def as_principal(self, principal: str | None) -> None:
        if principal is None:
            self.monkeypatch.delenv(caller.DEV_PRINCIPAL_ENV, raising=False)
        else:
            self.monkeypatch.setenv(caller.DEV_PRINCIPAL_ENV, principal)

    def run(self, principal: str | None, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        """Several calls on one client, all as ``principal``."""
        self.as_principal(principal)
        return asyncio.run(self._run(calls))

    def call(self, principal: str | None, tool: str, **arguments: Any) -> Any:
        return self.run(principal, [(tool, arguments)])[0]

    def call_as_configured(self, tool: str, **arguments: Any) -> Any:
        """One call with whatever caller the environment already holds, for tests that
        set auth up themselves."""
        return asyncio.run(self._run([(tool, arguments)]))[0]

    async def _run(self, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        async with Client(mcp) as client:
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    def list_tools(self) -> Any:
        async def _list() -> Any:
            async with Client(mcp) as client:
                return await client.list_tools()

        return asyncio.run(_list())


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> Tools:
    """Tool calls without a database requirement of their own; ask for ``seeded`` too when
    the call reads data."""
    return Tools(monkeypatch)


def error_text(result: Any) -> str:
    return "; ".join(getattr(c, "text", "") for c in (result.content or []))


def payload(result: Any) -> dict[str, Any]:
    """The structured response, or a failure naming the tool error."""
    assert not getattr(result, "is_error", False), f"tool error: {error_text(result)}"
    assert result.structured_content is not None, "no structured content"
    return result.structured_content


def last_line(tool: str) -> dict[str, Any]:
    """The most recent tool-call log line for ``tool``."""
    lines = [line for line in toollog.recent() if line.get("tool") == tool]
    assert lines, f"no tool-call log line for {tool}"
    return lines[-1]


# ---------------------------------------------------------------------------- no caller

# Fields that echo the request or label the answer rather than measure anything. Every
# other field in an empty response has to be an empty list, a zero, false or null.
LABELS = {
    "run_id", "scoring_model_version", "as_of_date", "as_of", "period_start", "period_end",
    "group_by", "engagement_ids",
}

# The single-engagement tools answer a scoped-out engagement the way they answer one that
# was not live in the period: a not-found tool error carrying no figures.
NOT_FOUND = {
    "get_engagement_burn": "No burn for engagement",
    "get_financials": "No financials for engagement",
}


def figures(value: Any, path: str = "") -> list[str]:
    """Every place in a response that carries something other than nothing."""
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            if key not in LABELS:
                found += figures(item, f"{path}.{key}" if path else key)
        return found
    if isinstance(value, list):
        return [f"{path}: {len(value)} item(s)"] if value else []
    if value is None or value is False:
        return []
    if isinstance(value, bool):
        return [f"{path}: true"]
    if isinstance(value, (int, float)):
        return [] if value == 0 else [f"{path}: {value}"]
    return [f"{path}: {value!r}"]


def read_calls(engagement_id: int) -> list[tuple[str, dict[str, Any]]]:
    """Every read tool with valid arguments, every grouping and both portfolio modes."""
    window = {"period_start": PERIOD_START, "period_end": AS_OF}
    return [
        ("list_engagements", {"as_of_date": AS_OF, "limit": 100}),
        ("list_engagements", {"as_of_date": AS_OF, "status": "active", "include_portfolio": True}),
        *[("get_time_summary", {**window, "group_by": mode}) for mode in GROUPINGS],
        ("get_time_summary", {**window, "engagement_ids": [engagement_id]}),
        ("get_engagement_burn", {"engagement_id": engagement_id, "as_of_date": AS_OF}),
        ("get_financials", {"engagement_id": engagement_id, "period": PERIOD}),
    ]


@pytest.fixture
def engagement_id(anchors) -> int:
    """An engagement live in the period, which every read tool answers for as the firm."""
    return sorted(anchors["active_engagement_ids"])[0]


def assert_nothing_back(tools: Tools, principal: str | None, engagement_id: int) -> None:
    """Every read tool answers ``principal`` with the empty shape, after answering
    bizdata-checks with figures for the same arguments (the control). Read through
    whatever environment the test has set, PGOPTIONS included."""
    calls = read_calls(engagement_id)
    assert {name for name, _ in calls} == {t.__name__ for t in READ_TOOLS}, "a read tool is not covered"

    control = tools.run(CHECKS, calls)
    for (name, arguments), result in zip(calls, control):
        body = payload(result)
        assert figures(body), f"control {name}({arguments}) as {CHECKS} came back empty"

    results = tools.run(principal, calls)
    for (name, arguments), result in zip(calls, results):
        if name in NOT_FOUND:
            assert result.is_error, f"{name} answered for {principal!r}"
            assert result.structured_content is None
            assert f"Error executing tool {name}: {NOT_FOUND[name]} {engagement_id}" in error_text(result)
            continue

        body = payload(result)
        assert figures(body) == [], f"{name}({arguments}) as {principal!r}"
        assert body["total_count"] == 0 and body["returned_count"] == 0
        if name == "list_engagements":
            assert body["engagements"] == [] and body["next_cursor"] is None
        if name == "get_time_summary":
            assert body["rows"] == [] and body["truncated"] is False
            assert body["data_completeness"]["weeks"] == []
