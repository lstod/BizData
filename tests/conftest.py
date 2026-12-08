"""Shared fixtures for the scoping tests.

The suite runs against the local Postgres on 5433, seeded once per session with seed 42 as
the owner, and reads the way the server reads: as ``mcp_readonly`` through the read DSN, with
the caller bound through ``BIZDATA_DEV_PRINCIPAL``. The owner connection is for the things
only the owner can see whole: the access rows the assertions are measured against, and the
catalog.

Tools run through ``Client(mcp)`` in memory, as scripts/check_tools.py drives them, with
``asyncio.run`` inside an ordinary test function rather than an async plugin. Each test
starts with no caller and auth off, so a principal is always something a test chose.

Which partners to compare is read from ``engagement_access`` rather than written down, so
a change to the generator's staffing moves the tests with it instead of quietly testing
people who no longer lead anything.
"""

from __future__ import annotations

import asyncio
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
# libpq reads PGOPTIONS on every connect, so an exported `-c app.person_id=...` would hand every
# mcp_readonly session a caller and the no-caller tests would pass against the wrong thing.
os.environ.pop("PGOPTIONS", None)

import psycopg  # noqa: E402
from mcp import Client  # noqa: E402

from check_tools import anchors_for, reseed  # noqa: E402
from server import caller, db, toollog  # noqa: E402
from server.app import mcp  # noqa: E402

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


@contextmanager
def as_caller(conn: psycopg.Connection, person_id: int | None) -> Iterator[psycopg.Connection]:
    """One transaction with ``app.person_id`` set the way server/db.py sets it."""
    with conn.transaction():
        value = "" if person_id is None else str(person_id)
        conn.execute("select set_config('app.person_id', %s, true)", (value,))
        yield conn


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
