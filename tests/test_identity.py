"""AC-18 and AC-1 across every fixture seed: scoping changes who can ask, never the answer.

For each of the seventeen fixture seeds: reseed, then for every person who leads at least
one engagement, read the four per-engagement views as that person and compare with what
bizdata-checks reads for the same engagements, row for row; and read portfolio_coverage_v1
as each of them and compare with the firm's. This is the guard the harnesses cannot be:
they run firm-wide, so a figure that moved for one partner would pass every one of them.
It is also where AC-1's access and principal rows are checked against ``generate(seed)``
on every seed rather than only on 42.

Reads go through set_config inside a transaction on one mcp_readonly connection rather
than through the tools: the views are what the tools read, and seventeen seeds times every
leader through Client(mcp) would be most of an hour on a shared machine.

Marked slow and deselected by default. Reseeds 42 when it finishes, pass or fail, so the
modules after it find the session's seed.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from conftest import (
    CHECKS_ID,
    ENGAGEMENT_VIEWS,
    FIXTURE_SEEDS,
    OWNER_DSN,
    PERIOD,
    READ_DSN,
    SEED,
    as_caller,
    reseed,
)
from generator import generate

COVERAGE = "portfolio_coverage_v1"


def _sortable(row: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(repr(v) for v in row)


def _rows(conn: psycopg.Connection, person_id: int, relation: str) -> tuple[list[str], list[tuple]]:
    with as_caller(conn, person_id):
        cur = conn.execute(f"select * from {relation}")
        names = [d.name for d in cur.description]
        return names, sorted(cur.fetchall(), key=_sortable)


def _check_seed(seed: int, owner: psycopg.Connection, ro: psycopg.Connection) -> list[str]:
    problems: list[str] = []

    portfolio = generate(seed, PERIOD)
    access = set(owner.execute("select person_id, engagement_id, role from engagement_access").fetchall())
    principals = set(owner.execute("select sub, person_id, kind from principal_map").fetchall())
    if access != set(portfolio.access):
        problems.append(f"seed {seed}: engagement_access differs from generate() "
                        f"({len(access - set(portfolio.access))} extra, {len(set(portfolio.access) - access)} missing)")
    if principals != set(portfolio.principals):
        problems.append(f"seed {seed}: principal_map differs from generate()")

    leaders = sorted({pid for pid, _, role in access if role == "lead"})
    if not leaders:
        problems.append(f"seed {seed}: nobody leads anything")
    engagements_of: dict[int, set[int]] = {}
    for pid, eid, _ in access:
        engagements_of.setdefault(pid, set()).add(eid)

    firm: dict[str, tuple[list[str], list[tuple]]] = {
        view: _rows(ro, CHECKS_ID, view) for view in (*ENGAGEMENT_VIEWS, COVERAGE)
    }
    for view, (_, rows) in firm.items():
        if not rows:
            problems.append(f"seed {seed}: {view} is empty as bizdata-checks")

    for leader in leaders:
        mine = engagements_of[leader]
        for view in ENGAGEMENT_VIEWS:
            names, firm_rows = firm[view]
            key = names.index("engagement_id")
            expected = [r for r in firm_rows if r[key] in mine]
            got_names, got = _rows(ro, leader, view)
            if got_names != names or got != expected:
                differing = len(set(got) ^ set(expected))
                problems.append(
                    f"seed {seed}: {view} as person {leader} differs from bizdata-checks "
                    f"({len(got)} vs {len(expected)} rows, {differing} differ)"
                )
        _, coverage = _rows(ro, leader, COVERAGE)
        if coverage != firm[COVERAGE][1]:
            problems.append(f"seed {seed}: {COVERAGE} as person {leader} differs from bizdata-checks")

    return problems


@pytest.mark.slow
def test_identity_on_every_fixture_seed():
    """AC-18: on every fixture seed, the four per-engagement views' rows for a leader's
    engagements are identical as that leader and as bizdata-checks, and
    portfolio_coverage_v1 is identical for every leader. AC-1: the access and principal
    rows equal generate(seed)'s on every seed."""
    problems: list[str] = []
    checked: list[int] = []
    try:
        for seed in FIXTURE_SEEDS:
            reseed(seed, OWNER_DSN)
            with psycopg.connect(OWNER_DSN, autocommit=True) as owner, \
                    psycopg.connect(READ_DSN, autocommit=True) as ro:
                ro.execute("set jit = off")
                problems += _check_seed(seed, owner, ro)
            checked.append(seed)
    finally:
        reseed(SEED, OWNER_DSN)

    assert checked == list(FIXTURE_SEEDS)
    assert not problems, "\n".join(problems)
