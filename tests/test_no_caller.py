"""AC-6 and AC-8: no caller, or a caller nobody knows, sees nothing.

Two layers, because either alone could pass for the wrong reason. Raw SQL as mcp_readonly
proves the database fails closed whatever the server does; the tools prove the server
binds no caller rather than some default one, and that what comes back is the empty shape
rather than an error a client might retry into something worse.

Every check has a positive control as bizdata-checks with the same arguments, so an empty
answer is evidence of scoping and not of an engagement id or a date that matches nothing.
"""

from __future__ import annotations

from typing import Any

import pytest

from conftest import (
    AS_OF,
    CHECKS,
    CHECKS_ID,
    DEFINER_FUNCTIONS,
    PERIOD,
    PERIOD_START,
    SCOPED_TABLES,
    UNSCOPED_TABLES,
    VIEWS,
    as_caller,
    column,
    error_text,
    last_line,
    payload,
    scalar,
)
from server import db, toollog
from server.tools import READ_TOOLS
from server.tools.get_time_summary import GROUPINGS

UNKNOWN = "nobody"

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


def assert_nothing_back(tools, principal: str | None, engagement_id: int) -> None:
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


# ---------------------------------------------------------------------------------- SQL


def test_every_scoped_table_view_and_function_is_empty(owner_conn, ro_conn):
    """AC-6: as mcp_readonly with app.person_id unset, every table except the three
    scoring tables and principal_map, every view, and both definer functions return 0 rows."""
    tables = set(column(owner_conn, "select tablename from pg_tables where schemaname = 'public'"))
    assert tables == set(SCOPED_TABLES) | set(UNSCOPED_TABLES)
    views = set(column(owner_conn, "select viewname from pg_views where schemaname = 'public'"))
    assert views == set(VIEWS)

    sources = [*SCOPED_TABLES, *VIEWS, *(f"{fn}()" for fn in DEFINER_FUNCTIONS)]

    with as_caller(ro_conn, CHECKS_ID):
        control = {s: scalar(ro_conn, f"select count(*) from {s}") for s in sources}
    assert all(control.values()), f"empty even as {CHECKS}: {[s for s, n in control.items() if not n]}"

    unset = {s: scalar(ro_conn, f"select count(*) from {s}") for s in sources}
    assert unset == dict.fromkeys(sources, 0)

    # The state a transaction-local set leaves behind is '' rather than unset.
    with as_caller(ro_conn, None):
        empty = {s: scalar(ro_conn, f"select count(*) from {s}") for s in sources}
    assert empty == dict.fromkeys(sources, 0)

    # The exemptions are readable, which is what lets the caller be resolved at all.
    for table in UNSCOPED_TABLES:
        assert scalar(ro_conn, f"select count(*) from {table}") > 0, table


# -------------------------------------------------------------------------------- tools


def test_every_read_tool_returns_the_empty_shape(seeded, tools, engagement_id):
    """AC-6: through the server with no caller (auth off, no dev principal), every read
    tool's response has empty row lists, total_count 0, every count 0 and every other
    aggregate 0 or null; single-engagement tools answer not-found."""
    assert_nothing_back(tools, None, engagement_id)


def test_no_caller_is_logged_as_no_one(seeded, tools):
    """AC-6: the tool-call line for a call with no caller records no person and no kind."""
    toollog.forget()
    payload(tools.call(None, "list_engagements", as_of_date=AS_OF))
    line = last_line("list_engagements")
    assert (line["caller_person_id"], line["caller_kind"]) == (None, None)
    assert line["total_count"] == 0


def test_unknown_sub(seeded, tools, engagement_id, monkeypatch):
    """AC-8: a subject principal_map does not know behaves exactly like no caller, and
    the log records no person."""
    monkeypatch.setenv("BIZDATA_DEV_PRINCIPAL", UNKNOWN)
    assert db.resolve_caller() == (None, None)

    assert_nothing_back(tools, UNKNOWN, engagement_id)

    toollog.forget()
    payload(tools.call(UNKNOWN, "get_time_summary", period_start=PERIOD_START, period_end=AS_OF))
    line = last_line("get_time_summary")
    assert (line["caller_person_id"], line["caller_kind"]) == (None, None)
    assert UNKNOWN not in str(line)


def test_unknown_sub_in_sql(ro_conn):
    """AC-8: the server's caller statement resolves an unknown sub to the empty setting,
    and the query after it in the same transaction sees nothing."""
    with ro_conn.transaction():
        row = ro_conn.execute(db.to_pyformat(db.CALLER_SQL), {"caller_sub": UNKNOWN}).fetchone()
        assert row == ("", None, False)
        assert scalar(ro_conn, "select count(*) from engagement_health_v1") == 0
