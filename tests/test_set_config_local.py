"""AC-9: a caller set with set_config(..., true) ends with its transaction.

This is the property that makes one transaction per query safe on a reused session: the
Data API pools sessions behind its HTTPS calls, and a setting that outlived its transaction
would be the next caller's scope.
"""

from __future__ import annotations

import psycopg

from conftest import CHECKS, CHECKS_ID, READ_DSN, as_caller, scalar
from server import db

UNSET = "select nullif(current_setting('app.person_id', true), '')"


def test_later_transaction_sees_nothing(ro_conn):
    """AC-9: on one connection, a transaction after the one that set the caller returns
    0 rows, from a table and from a view."""
    with as_caller(ro_conn, CHECKS_ID):
        assert scalar(ro_conn, "select count(*) from engagements") > 0
        assert scalar(ro_conn, "select count(*) from engagement_health_v1") > 0

    with ro_conn.transaction():
        assert scalar(ro_conn, UNSET) is None
        assert scalar(ro_conn, "select count(*) from engagements") == 0
        assert scalar(ro_conn, "select count(*) from engagement_health_v1") == 0


def test_commit_and_rollback_both_end_it(seeded):
    """AC-9: without autocommit, the caller is gone after a commit and after a rollback."""
    with psycopg.connect(READ_DSN) as conn:
        for end in (conn.commit, conn.rollback):
            conn.execute("select set_config('app.person_id', %s, true)", (str(CHECKS_ID),))
            assert scalar(conn, "select count(*) from time_entries") > 0
            end()
            assert scalar(conn, UNSET) is None
            assert scalar(conn, "select count(*) from time_entries") == 0
            conn.rollback()


def test_the_servers_own_statement_is_transaction_local(ro_conn):
    """AC-9: db.CALLER_SQL, the statement every query starts with, resolves the sub and
    sets the caller for its own transaction only."""
    with ro_conn.transaction():
        row = ro_conn.execute(db.to_pyformat(db.CALLER_SQL), {"caller_sub": CHECKS}).fetchone()
        assert row == (str(CHECKS_ID), "service", False)
        assert scalar(ro_conn, "select count(*) from invoices") > 0

    with ro_conn.transaction():
        assert scalar(ro_conn, UNSET) is None
        assert scalar(ro_conn, "select count(*) from invoices") == 0
