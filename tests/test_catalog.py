"""AC-3, AC-4, AC-5, AC-19: what the catalog says about roles, policies, views and functions.

Round 3 moved the caller from a setting into current_person() (db/caller.sql), so the
policies, both definer functions and the coverage view are checked for that call, and the
two verifier functions for the same properties the definer functions have. The full sweep of
what the read role can reach in caller_auth is test_caller_keys.py.

Read as the owner, because the catalog answers for everything regardless of who asks and
the owner is the one role guaranteed to be able to see the policies' text. Behaviour, as
opposed to declaration, is test_no_caller.py and test_partner_scoping.py.
"""

from __future__ import annotations

import re
import subprocess
import sys

import pytest

from conftest import (
    AS_OF,
    CHECKS,
    CHECKS_ID,
    DEFINER_FUNCTIONS,
    OWNER_DSN,
    PERIOD,
    READ_DSN,
    REPO_ROOT,
    SCOPED_TABLES,
    SEED,
    UNSCOPED_TABLES,
    VIEWS,
    as_caller,
    column,
    error_text,
    scalar,
)
from server import db

ENGAGEMENT_KEYED = ("engagements", "time_entries", "invoices", "sow_line_items")
DEFINER_READS = ("time_entries", "engagements", "invoices", "engagement_access")
# How pg_policies and pg_get_viewdef render `(select current_person())`: an uncorrelated
# sub-select, which is what lets the planner run it once as an InitPlan (test_initplan.py).
CALLER = "( SELECT current_person() AS current_person)"
VERIFIERS = ("verify_caller", "current_person")

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


# --------------------------------------------------------------------------------- AC-3


def test_mcp_readonly_role(owner_conn):
    """AC-3: mcp_readonly exists, is neither superuser nor BYPASSRLS, and can only SELECT."""
    row = owner_conn.execute(
        "select rolsuper, rolbypassrls, rolcanlogin from pg_roles where rolname = 'mcp_readonly'"
    ).fetchone()
    assert row == (False, False, True)

    relations = column(
        owner_conn,
        "select relname from pg_class where relnamespace = 'public'::regnamespace and relkind in ('r', 'v')",
    )
    assert set(SCOPED_TABLES) | set(UNSCOPED_TABLES) | set(VIEWS) <= set(relations)
    for relation in relations:
        held = {
            p for p in PRIVILEGES
            if scalar(owner_conn, "select has_table_privilege('mcp_readonly', %s, %s)", (f"public.{relation}", p))
        }
        assert held == {"SELECT"}, f"mcp_readonly on {relation}: {sorted(held)}"
    assert scalar(owner_conn, "select has_schema_privilege('mcp_readonly', 'public', 'CREATE')") is False


def test_read_dsn_passes_the_privilege_check(seeded, monkeypatch):
    """AC-3: the read DSN the server uses is accepted by the refusal check."""
    monkeypatch.setattr(db, "_checked_dsns", set())
    assert db.LocalBackend(READ_DSN).resolve() == (None, None)
    assert READ_DSN in db._checked_dsns


def test_refuses_superuser(owner_conn, monkeypatch, tools):
    """AC-3: pointed at the owner, a superuser, the server's query path refuses to run,
    both from db.query and through a tool."""
    assert scalar(owner_conn, "select rolsuper from pg_roles where rolname = current_user") is True

    monkeypatch.setenv("BIZDATA_READ_DSN", OWNER_DSN)
    monkeypatch.setattr(db, "_checked_dsns", set())
    monkeypatch.setenv("BIZDATA_DEV_PRINCIPAL", CHECKS)

    with pytest.raises(db.QueryError, match="superuser or BYPASSRLS"):
        db.query("scoring_model_version")
    # A refusal is not remembered as a pass.
    assert OWNER_DSN not in db._checked_dsns
    with pytest.raises(db.QueryError, match="superuser or BYPASSRLS"):
        db.resolve_caller()

    result = tools.call(CHECKS, "list_engagements", as_of_date=AS_OF)
    assert result.is_error
    assert "Refusing to query as a superuser or BYPASSRLS role" in error_text(result)


def test_refuses_bypassrls(monkeypatch):
    """AC-3: a BYPASSRLS role that is not a superuser is refused the same way. No such
    role exists locally, so the check is fed the answer pg_roles would give for one."""

    class Conn:
        def execute(self, sql):
            assert "rolbypassrls" in sql and "rolsuper" in sql
            return self

        def fetchone(self):
            return {"bypasses": True}

    monkeypatch.setattr(db, "_checked_dsns", set())
    backend = db.LocalBackend("postgresql://bypasser@localhost:5433/bizdata")
    with pytest.raises(db.QueryError, match="superuser or BYPASSRLS"):
        backend._refuse_privileged(Conn())
    assert backend.dsn not in db._checked_dsns


# --------------------------------------------------------------------------------- AC-4


def test_row_level_security_enabled_and_forced(owner_conn):
    """AC-4: every scoped table has relrowsecurity and relforcerowsecurity; the reference
    tables and principal_map have neither."""
    flags = {
        name: (rls, force)
        for name, rls, force in owner_conn.execute(
            "select relname, relrowsecurity, relforcerowsecurity from pg_class "
            "where relnamespace = 'public'::regnamespace and relkind = 'r'"
        ).fetchall()
    }
    assert set(flags) == set(SCOPED_TABLES) | set(UNSCOPED_TABLES)
    for table in SCOPED_TABLES:
        assert flags[table] == (True, True), table
    for table in UNSCOPED_TABLES:
        assert flags[table] == (False, False), table


def test_policies(owner_conn):
    """AC-4: one select policy per scoped table, to mcp_readonly only, keyed off the
    caller's engagement_access rows; scope_definer's read-all policies on exactly the four
    tables the definer functions read; nothing granted to PUBLIC."""
    policies = {
        (table, name): (roles, cmd, permissive, qual)
        for table, name, roles, cmd, permissive, qual in owner_conn.execute(
            "select tablename, policyname, roles, cmd, permissive, qual from pg_policies "
            "where schemaname = 'public'"
        ).fetchall()
    }
    expected = {(t, "scope_by_caller") for t in SCOPED_TABLES} | {
        (t, "scope_definer_reads_all") for t in DEFINER_READS
    }
    assert set(policies) == expected

    for (table, name), (roles, cmd, permissive, qual) in policies.items():
        assert cmd == "SELECT", (table, name)
        assert permissive == "PERMISSIVE", (table, name)
        assert "public" not in roles, (table, name)
        if name == "scope_definer_reads_all":
            assert list(roles) == ["scope_definer"], (table, name)
            assert qual == "true", (table, name)
            continue

        assert list(roles) == ["mcp_readonly"], (table, name)
        assert "current_setting" not in qual, (table, qual)
        if table in ENGAGEMENT_KEYED:
            assert "engagement_access" in qual and CALLER in qual, (table, qual)
        elif table == "engagement_access":
            assert "person_id" in qual and CALLER in qual, qual
        elif table == "clients":
            assert "engagements" in qual, qual
        elif table == "people":
            assert "time_entries" in qual and CALLER in qual, qual


def test_definer_functions_and_coverage_view_ask_current_person(owner_conn):
    """Round 3, AC-4: both definer functions and portfolio_coverage_v1 decide the caller
    through current_person() as a sub-select and read no setting of their own."""
    for fn in DEFINER_FUNCTIONS:
        source = scalar(
            owner_conn,
            "select prosrc from pg_proc where proname = %s and pronamespace = 'public'::regnamespace",
            (fn,),
        )
        assert "(select current_person())" in source, fn
        assert "current_setting" not in source, fn

    view = scalar(owner_conn, "select pg_get_viewdef('public.portfolio_coverage_v1'::regclass)")
    assert CALLER in view
    assert "current_setting" not in view


def test_verifier_functions(owner_conn):
    """Round 3, AC-3: verify_caller and current_person are security definer and stable,
    owned by caller_verifier, pin search_path to public, pg_temp, are not executable by
    PUBLIC, and are executable by exactly the roles that call them: mcp_readonly both,
    scope_definer current_person only, because its two functions call it."""
    expected_exec = {
        "verify_caller": {"mcp_readonly": True, "scope_definer": False},
        "current_person": {"mcp_readonly": True, "scope_definer": True},
    }
    for fn in VERIFIERS:
        row = owner_conn.execute(
            """
            select p.prosecdef, p.provolatile, r.rolname, p.proconfig,
                   exists (
                       select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                       where a.grantee = 0 and a.privilege_type = 'EXECUTE'
                   ),
                   has_function_privilege('mcp_readonly', p.oid, 'EXECUTE'),
                   has_function_privilege('scope_definer', p.oid, 'EXECUTE')
            from pg_proc p
            join pg_roles r on r.oid = p.proowner
            where p.proname = %s and p.pronamespace = 'public'::regnamespace
            """,
            (fn,),
        ).fetchone()
        assert row is not None, f"{fn} does not exist"
        secdef, volatile, owner, config, public_exec, ro_exec, definer_exec = row
        assert secdef is True, fn
        assert volatile == "s", fn
        assert owner == "caller_verifier", fn
        assert config == ["search_path=public, pg_temp"], fn
        assert public_exec is False, f"{fn} is executable by PUBLIC"
        assert {"mcp_readonly": ro_exec, "scope_definer": definer_exec} == expected_exec[fn], fn


# --------------------------------------------------------------------------------- AC-5


def _view_options(conn) -> dict[str, list[str]]:
    return {
        name: list(options or [])
        for name, options in conn.execute(
            "select relname, reloptions from pg_class "
            "where relnamespace = 'public'::regnamespace and relkind = 'v'"
        ).fetchall()
    }


def test_views_are_security_invoker(owner_conn):
    """AC-5: all seven views carry security_invoker=true."""
    options = _view_options(owner_conn)
    assert set(options) == set(VIEWS)
    for view, opts in options.items():
        assert "security_invoker=true" in opts, f"{view}: {opts}"


def test_views_stay_security_invoker_after_views_only(owner_conn):
    """AC-5: `seed.py --views-only` re-applies the views and they keep security_invoker;
    it leaves the access rows and the policies alone."""
    policies_before = scalar(owner_conn, "select count(*) from pg_policies where schemaname = 'public'")
    access_before = scalar(owner_conn, "select count(*) from engagement_access")

    subprocess.run(
        [
            sys.executable, str(REPO_ROOT / "scripts" / "seed.py"),
            "--seed", str(SEED), "--period", PERIOD, "--dsn", OWNER_DSN,
            "--backend", "local", "--views-only",
        ],
        check=True, capture_output=True,
    )

    options = _view_options(owner_conn)
    assert set(options) == set(VIEWS)
    for view, opts in options.items():
        assert "security_invoker=true" in opts, f"{view} after --views-only: {opts}"
    assert scalar(owner_conn, "select count(*) from pg_policies where schemaname = 'public'") == policies_before
    assert scalar(owner_conn, "select count(*) from engagement_access") == access_before


# -------------------------------------------------------------------------------- AC-19

DEFINER_COLUMNS = {
    "firm_coverage_weeks": [
        "week_start", "week_end", "engagements_active", "engagements_reporting",
        "pct_active_reporting", "firm_wide_gap",
    ],
    "client_payment_days": ["client_id", "paid_at", "days_to_pay"],
}
IDENTIFIER = re.compile(r"(^|_)(engagement|person)_id$|^id$")


def test_definer_functions(owner_conn, ro_conn):
    """AC-19: both functions are security definer, owned by scope_definer (not superuser,
    not BYPASSRLS, no login), pin search_path, are not executable by PUBLIC, are executable
    by mcp_readonly, and return no engagement or person id."""
    assert set(DEFINER_COLUMNS) == set(DEFINER_FUNCTIONS)
    for fn in DEFINER_FUNCTIONS:
        row = owner_conn.execute(
            """
            select p.prosecdef, r.rolname, r.rolsuper, r.rolbypassrls, r.rolcanlogin, p.proconfig,
                   exists (
                       select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                       where a.grantee = 0 and a.privilege_type = 'EXECUTE'
                   ),
                   has_function_privilege('mcp_readonly', p.oid, 'EXECUTE')
            from pg_proc p
            join pg_roles r on r.oid = p.proowner
            where p.proname = %s and p.pronamespace = 'public'::regnamespace
            """,
            (fn,),
        ).fetchone()
        assert row is not None, f"{fn} does not exist"
        secdef, owner, rolsuper, bypass, login, config, public_exec, ro_exec = row
        assert secdef is True, fn
        assert owner == "scope_definer", fn
        assert (rolsuper, bypass, login) == (False, False, False), fn
        assert "search_path=public, pg_temp" in (config or []), fn
        assert public_exec is False, f"{fn} is executable by PUBLIC"
        assert ro_exec is True, f"{fn} is not executable by mcp_readonly"

        with as_caller(ro_conn, CHECKS_ID):
            cur = ro_conn.execute(f"select * from {fn}() limit 0")
            names = [d.name for d in cur.description]
        assert names == DEFINER_COLUMNS[fn], fn
        assert not [n for n in names if IDENTIFIER.search(n)], f"{fn} returns an id column: {names}"
