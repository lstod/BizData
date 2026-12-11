"""AC-7: verification runs once per policy, not once per row.

Every policy calls ``(select current_person())``. Uncorrelated, that sub-select is planned as
an InitPlan and run once per execution; written bare, a function that checks an HMAC would be
a per-row Filter and the cost of a query would grow with the table. Two ways of seeing it:

- The plan. EXPLAIN (VERBOSE) as mcp_readonly with a valid token, on every scoped table and
  every view: wherever current_person() appears, it is inside an InitPlan subtree, and every
  other node refers to the InitPlan's output parameter instead.
- The count. pg_stat_get_xact_function_calls counts calls in the current transaction when
  track_functions is 'all', which only a superuser may set. So the owner sets it and then
  ``set role mcp_readonly``, which keeps the setting and makes the policies apply as they do
  for the server. The queries are the ones the four timed tools actually send, captured from
  the server's backend and replayed one per transaction with the caller's token, as a partner
  and as the service; then the same on a seed where each caller sees a different number of
  rows. The counts must be equal, and far below the rows read: they depend on the plan's
  shape, never on how many rows it reads.

Reseeds 9001 for the second count, and 42 again afterwards whatever happens.
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import psycopg
import pytest

from conftest import (
    AS_OF,
    CHECKS,
    OWNER_DSN,
    PERIOD,
    PERIOD_START,
    READ_DSN,
    SCOPED_TABLES,
    SEED,
    VIEWS,
    anchors_for,
    as_caller,
    dev_signed,
    pick_partners,
    reseed,
    scalar,
    with_token,
)
from server import db

OTHER_SEED = 9001
FUNCTION = "current_person"
COUNT = "select coalesce(pg_stat_get_xact_function_calls('public.current_person()'::regprocedure), 0)"


def references(plan: dict[str, Any], in_initplan: bool = False) -> Iterator[tuple[str, str, bool]]:
    """(node type, field, inside an InitPlan) for every plan field naming current_person()."""
    inside = in_initplan or plan.get("Parent Relationship") == "InitPlan"
    for key, value in plan.items():
        if key != "Plans" and FUNCTION in json.dumps(value):
            yield plan["Node Type"], key, inside
    for child in plan.get("Plans", []):
        yield from references(child, inside)


@pytest.mark.parametrize("relation", [*SCOPED_TABLES, *VIEWS])
def test_current_person_only_in_initplans(ro_conn, relation):
    """AC-7: in the verbose plan of a select on each scoped table and view, as mcp_readonly
    with a valid token, current_person() appears and only inside InitPlan nodes."""
    with as_caller(ro_conn, CHECKS):
        [[plan]] = ro_conn.execute(
            f"explain (verbose, costs off, format json) select * from {relation}"
        ).fetchone()
    found = list(references(plan["Plan"]))
    assert found, f"{relation}: current_person() is not in the plan"
    outside = [(node, field) for node, field, inside in found if not inside]
    assert not outside, f"{relation}: current_person() outside an InitPlan in {outside}"


# ------------------------------------------------------------------------------- counts


def _tool_calls(engagement_id: int) -> dict[str, dict[str, Any]]:
    return {
        "list_engagements": {"as_of_date": AS_OF, "limit": 100},
        "get_engagement_burn": {"engagement_id": engagement_id, "as_of_date": AS_OF},
        "get_time_summary": {"period_start": PERIOD_START, "period_end": AS_OF, "group_by": "engagement"},
        "get_financials": {"engagement_id": engagement_id, "period": PERIOD},
    }


def _capture(tools, monkeypatch, principal: str, tool: str, arguments: dict[str, Any]) -> list[tuple[str, dict]]:
    """The statements one tool call sends to the database, with their parameters."""
    sent: list[tuple[str, dict]] = []
    real = db.LocalBackend.query

    def recording(self, sql, params=None):
        sent.append((sql, dict(params or {})))
        return real(self, sql, params)

    monkeypatch.setattr(db.LocalBackend, "query", recording)
    try:
        tools.call(principal, tool, **arguments)
    finally:
        # Restored here rather than left to monkeypatch's teardown: the replay must not
        # record its own statements.
        monkeypatch.setattr(db.LocalBackend, "query", real)
    assert sent, f"{tool} sent nothing"
    return sent


def _calls_per_query(statements: list[tuple[str, dict]], sub: str) -> list[int]:
    """current_person() calls for each statement, each in a transaction of its own with the
    caller's token, as mcp_readonly in a session the owner turned function tracking on for."""
    counts = []
    with psycopg.connect(OWNER_DSN, autocommit=True) as conn:
        conn.execute("set track_functions = 'all'")
        conn.execute("set jit = off")
        conn.execute("set role mcp_readonly")
        assert scalar(conn, "select current_user") == "mcp_readonly"
        for sql, params in statements:
            text, values = (db.to_pyformat(sql), params) if params else (sql, None)
            with with_token(conn, dev_signed(sub)):
                conn.execute(text, values).fetchall()
                counts.append(scalar(conn, COUNT))
    return counts


def _visible_rows(sub: str) -> int:
    """Rows ``sub`` can see across the scoped tables: the size that differs between seeds.
    Every fixture seed has the same number of time entries, but not of invoices, SOW lines
    or access rows, and a partner's share of all of them moves a long way."""
    with psycopg.connect(READ_DSN, autocommit=True) as conn, as_caller(conn, sub):
        return sum(scalar(conn, f"select count(*) from {t}") for t in SCOPED_TABLES)


def _measure(tools, monkeypatch, seed: int) -> tuple[dict[str, list[int]], dict[str, int]]:
    """Per tool and caller, the per-statement call counts; and per caller, the rows visible."""
    with psycopg.connect(OWNER_DSN, autocommit=True) as owner:
        partner = pick_partners(owner)[0]
    live = set(anchors_for(seed)["active_engagement_ids"])
    engagement_id = min((partner.engagements & live) or partner.engagements)

    measured, sizes = {}, {}
    for who, sub in (("partner", partner.sub), ("service", CHECKS)):
        sizes[who] = _visible_rows(sub)
        for tool, arguments in _tool_calls(engagement_id).items():
            statements = _capture(tools, monkeypatch, sub, tool, arguments)
            measured[f"{tool}/{who}"] = _calls_per_query(statements, sub)
    return measured, sizes


def test_calls_do_not_grow_with_rows(seeded, tools, monkeypatch, record_property):
    """AC-7: for each of the four timed tools' queries, as a partner and as the service,
    current_person() is called at least once, far fewer times than there are rows (the
    service sees 40,000 time entries), and the same number of times on seed 42 and on seed
    9001, where each caller sees a different number of rows."""
    first, first_rows = _measure(tools, monkeypatch, SEED)
    try:
        reseed(OTHER_SEED, OWNER_DSN)
        second, second_rows = _measure(tools, monkeypatch, OTHER_SEED)
    finally:
        reseed(SEED, OWNER_DSN)

    summary = (
        f"current_person() calls per query: {first}; rows visible on seed {SEED} {first_rows}, "
        f"on seed {OTHER_SEED} {second_rows}"
    )
    print(summary)
    record_property("current_person_calls", summary)

    for who in first_rows:
        assert first_rows[who] != second_rows[who], who
    assert first_rows["service"] >= 40_000
    assert set(first) == set(second)
    for key, counts in first.items():
        assert counts and all(1 <= n < 100 for n in counts), (key, counts)
    assert second == first, f"seed {OTHER_SEED}: {second}"
