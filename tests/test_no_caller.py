"""AC-6 and AC-8: no caller, or a caller nobody knows, sees nothing.

Two layers, because either alone could pass for the wrong reason. Raw SQL as mcp_readonly
proves the database fails closed whatever the server does; the tools prove the server
binds no caller rather than some default one, and that what comes back is the empty shape
rather than an error a client might retry into something worse.

Every check has a positive control as bizdata-checks with the same arguments, so an empty
answer is evidence of scoping and not of an engagement id or a date that matches nothing.
"""

from __future__ import annotations

from conftest import (
    AS_OF,
    CHECKS,
    CHECKS_ID,
    DEFINER_FUNCTIONS,
    PERIOD_START,
    SCOPED_TABLES,
    UNSCOPED_TABLES,
    VIEWS,
    as_caller,
    assert_nothing_back,
    column,
    dev_signed,
    last_line,
    payload,
    scalar,
)
from server import db, toollog

UNKNOWN = "nobody"


# ---------------------------------------------------------------------------------- SQL


def test_every_scoped_table_view_and_function_is_empty(owner_conn, ro_conn):
    """AC-6: as mcp_readonly with no caller token, every table except the three scoring
    tables and principal_map, every view, and both definer functions return 0 rows."""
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

    # The state a transaction-local set leaves behind is '' rather than unset; the empty
    # token is also what the server binds for no caller.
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
    """AC-8: the server's caller statement, handed a correctly signed token for a sub
    principal_map does not know, resolves no one, and the query after it in the same
    transaction sees nothing. The same statement with no token does the same."""
    for token in (dev_signed(UNKNOWN), ""):
        with ro_conn.transaction():
            row = ro_conn.execute(db.to_pyformat(db.CALLER_SQL), {"caller_token": token}).fetchone()
            assert row == ("", None, False)
            assert scalar(ro_conn, "select current_person()") is None
            assert scalar(ro_conn, "select count(*) from engagement_health_v1") == 0
