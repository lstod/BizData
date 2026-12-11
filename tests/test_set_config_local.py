"""AC-9, and round 3's AC-8: a caller token set with set_config(..., true) ends with its
transaction.

This is the property that makes one transaction per query safe on a reused session: the
Data API pools sessions behind its HTTPS calls, and a token that outlived its transaction
would be the next caller's scope for as long as it stayed unexpired.
"""

from __future__ import annotations

import psycopg

from conftest import CHECKS, CHECKS_ID, READ_DSN, REPO_ROOT, as_caller, dev_signed, scalar
from server import db

UNSET = "select nullif(current_setting('app.caller_token', true), '')"

# Spelled in two halves so that this file does not match its own search.
OLD_SETTING = "app." + "person_id"
# The tests that set the old setting to show it is ignored.
IGNORED_PROOFS = {"test_caller_token.py"}


def test_later_transaction_sees_nothing(ro_conn):
    """AC-9: on one connection, a transaction after the one that set the caller returns
    0 rows, from a table and from a view, and current_person() is null."""
    with as_caller(ro_conn, CHECKS_ID):
        assert scalar(ro_conn, "select current_person()") == CHECKS_ID
        assert scalar(ro_conn, "select count(*) from engagements") > 0
        assert scalar(ro_conn, "select count(*) from engagement_health_v1") > 0

    with ro_conn.transaction():
        assert scalar(ro_conn, UNSET) is None
        assert scalar(ro_conn, "select current_person()") is None
        assert scalar(ro_conn, "select count(*) from engagements") == 0
        assert scalar(ro_conn, "select count(*) from engagement_health_v1") == 0


def test_commit_and_rollback_both_end_it(seeded):
    """AC-9: without autocommit, the token is gone after a commit and after a rollback."""
    with psycopg.connect(READ_DSN) as conn:
        for end in (conn.commit, conn.rollback):
            conn.execute("select set_config('app.caller_token', %s, true)", (dev_signed(CHECKS),))
            assert scalar(conn, "select count(*) from time_entries") > 0
            end()
            assert scalar(conn, UNSET) is None
            assert scalar(conn, "select count(*) from time_entries") == 0
            conn.rollback()


def test_the_servers_own_statement_is_transaction_local(ro_conn):
    """AC-8: db.CALLER_SQL, the statement every query starts with, sets app.caller_token for
    its own transaction only, and resolves the caller from the value set_config returned in
    that same statement."""
    token = dev_signed(CHECKS)
    with ro_conn.transaction():
        row = ro_conn.execute(db.to_pyformat(db.CALLER_SQL), {"caller_token": token}).fetchone()
        assert row == (str(CHECKS_ID), "service", False)
        assert scalar(ro_conn, "select current_setting('app.caller_token', true)") == token
        assert scalar(ro_conn, "select count(*) from invoices") > 0

    with ro_conn.transaction():
        assert scalar(ro_conn, UNSET) is None
        assert scalar(ro_conn, "select count(*) from invoices") == 0


def test_caller_sql_sets_the_token_with_is_local_true():
    """AC-8: the setting is written with set_config's is_local argument true, and the
    verifier is handed set_config's return value, so the order is a data dependency."""
    sql = " ".join(db.CALLER_SQL.split())
    assert "set_config('app.caller_token', :caller_token::text, true) as token" in sql
    assert "verify_caller(s.token)" in sql
    assert OLD_SETTING not in sql


def test_nothing_reads_or_writes_the_old_setting():
    """AC-8: no file under db/, server/ or scripts/ names the old person-id setting, and
    under tests/ only the tests proving it is ignored do. A setting nothing reads is noise,
    and one something still read would be a way round the token."""
    named = []
    for top in ("db", "server", "scripts", "tests"):
        for path in sorted((REPO_ROOT / top).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if OLD_SETTING in path.read_text(errors="replace"):
                named.append(path.relative_to(REPO_ROOT).as_posix())
    assert named == sorted(f"tests/{name}" for name in IGNORED_PROOFS), named
