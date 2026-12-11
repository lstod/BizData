"""AC-2 and AC-3: the read role cannot reach a caller key, by any route the catalog knows.

The keys sit in caller_auth.caller_keys, in a schema of their own because public carries
blanket and default grants to mcp_readonly, and pgcrypto sits there with them so that the
read role cannot compute an HMAC either. The only role besides the owner with any privilege
in that schema is caller_verifier, a NOLOGIN role that owns verify_caller and current_person
and nothing else. Every one of those statements is checked here from the catalog, as the
owner, plus the one behavioural check the catalog cannot stand in for: selecting a key as
mcp_readonly is refused.

AC-3 widens it to every SECURITY DEFINER function the read role can execute, in any schema:
a definer function is the one way a role reads past its own privileges, so the set has to be
exactly the four that were meant, with no bytea out of any of them.

The persistence check reseeds seed 42, the session's own seed, with a non-dev key present and
the dev key expired, so the tests after it find the database as they would have anyway.
"""

from __future__ import annotations

import os

import psycopg
import pytest

from conftest import (
    CHECKS_ID,
    OWNER_DSN,
    READ_DSN,
    SEED,
    caller_key,
    column,
    dev_signed,
    reseed,
    scalar,
    sign,
    with_token,
)
from server import signer

SCHEMA = "caller_auth"
KEYS = "caller_auth.caller_keys"
NON_OWNERS = ("mcp_readonly", "scope_definer")
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
SEARCH_PATH = ["search_path=public, pg_temp"]

DEFINER_OWNERS = {
    "verify_caller": "caller_verifier",
    "current_person": "caller_verifier",
    "firm_coverage_weeks": "scope_definer",
    "client_payment_days": "scope_definer",
}


def _caller_auth_functions(conn) -> list[tuple[int, str]]:
    return conn.execute(
        "select p.oid::int, p.oid::regprocedure::text from pg_proc p "
        "where p.pronamespace = %s::regnamespace order by 2",
        (SCHEMA,),
    ).fetchall()


# --------------------------------------------------------------------------------- AC-2


def test_read_role_has_no_way_into_caller_auth(owner_conn):
    """AC-2: neither mcp_readonly nor scope_definer has USAGE or CREATE on caller_auth or
    any privilege on caller_keys, and the table has no grant to PUBLIC."""
    for role in NON_OWNERS:
        for privilege in ("USAGE", "CREATE"):
            assert scalar(owner_conn, "select has_schema_privilege(%s, %s, %s)", (role, SCHEMA, privilege)) is False, (role, privilege)
        for privilege in TABLE_PRIVILEGES:
            assert scalar(owner_conn, "select has_table_privilege(%s, %s, %s)", (role, KEYS, privilege)) is False, (role, privilege)
        assert scalar(owner_conn, "select has_any_column_privilege(%s, %s, 'SELECT')", (role, KEYS)) is False, role

    public_grants = scalar(
        owner_conn,
        "select count(*) from pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
        "where c.oid = %s::regclass and a.grantee = 0",
        (KEYS,),
    )
    assert public_grants == 0


def test_no_role_but_the_verifier_can_execute_anything_in_caller_auth(owner_conn):
    """AC-2: on every function in caller_auth (pgcrypto's), has_function_privilege is false
    for mcp_readonly and scope_definer and nothing is granted to PUBLIC; caller_verifier can
    execute exactly hmac(bytea, bytea, text) and digest(bytea, text)."""
    functions = _caller_auth_functions(owner_conn)
    assert len(functions) > 30, "pgcrypto's functions are not in caller_auth"

    verifier_can = set()
    for oid, signature in functions:
        for role in NON_OWNERS:
            assert scalar(owner_conn, "select has_function_privilege(%s, %s::oid, 'EXECUTE')", (role, oid)) is False, (role, signature)
        public = scalar(
            owner_conn,
            "select count(*) from pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "where p.oid = %s::oid and a.grantee = 0",
            (oid,),
        )
        assert public == 0, f"{signature} is executable by PUBLIC"
        if scalar(owner_conn, "select has_function_privilege('caller_verifier', %s::oid, 'EXECUTE')", (oid,)):
            verifier_can.add(signature)
    assert verifier_can == {"caller_auth.hmac(bytea,bytea,text)", "caller_auth.digest(bytea,text)"}


def test_pgcrypto_lives_in_caller_auth(owner_conn):
    """AC-2: pgcrypto's extnamespace is caller_auth, and no hmac() exists anywhere else."""
    assert scalar(owner_conn, "select extnamespace::regnamespace::text from pg_extension where extname = 'pgcrypto'") == SCHEMA
    assert column(owner_conn, "select pronamespace::regnamespace::text from pg_proc where proname = 'hmac'") == [SCHEMA, SCHEMA]


def test_selecting_a_key_as_the_read_role_is_refused(ro_conn):
    """AC-2: as mcp_readonly, reading caller_keys or calling pgcrypto's hmac() fails with
    permission denied for the schema, and the error carries no key material."""
    for sql in (
        f"select * from {KEYS}",
        f"select secret from {KEYS} where kid = 'dev'",
        "select caller_auth.hmac('x'::bytea, 'y'::bytea, 'sha256')",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="permission denied for schema caller_auth") as raised:
            ro_conn.execute(sql)
        assert signer.DEV_KEY.hex() not in str(raised.value)


def test_a_reseed_keeps_keys(owner_conn):
    """AC-2: a full reseed leaves a non-dev key exactly as it was, and tokens it signs still
    verify afterwards (principal_map and the verifier's grant on it are recreated); the dev
    key's upsert makes a dev key that was expired, or not yet valid, live again with the same
    secret."""
    secret = os.urandom(32)
    kid = "test-ac2-persists"
    with caller_key(owner_conn, kid, secret, not_before="now() - interval '1 hour'",
                    not_after="now() + interval '1 day'"):
        before = owner_conn.execute(f"select * from {KEYS} where kid = %s", (kid,)).fetchone()
        owner_conn.execute(f"update {KEYS} set not_before = now() + interval '1 hour', "
                           f"not_after = now() - interval '1 minute' where kid = 'dev'")
        try:
            reseed(SEED, OWNER_DSN)
            after = owner_conn.execute(f"select * from {KEYS} where kid = %s", (kid,)).fetchone()
            dev = owner_conn.execute(
                f"select secret, not_before <= now(), not_after from {KEYS} where kid = 'dev'").fetchone()
        finally:
            owner_conn.execute(f"update {KEYS} set not_before = least(not_before, now()), not_after = null "
                               f"where kid = 'dev'")

        assert after == before
        assert dev == (signer.DEV_KEY, True, None)
        with psycopg.connect(READ_DSN, autocommit=True) as ro, \
                with_token(ro, dev_signed("bizdata-checks")):
            assert scalar(ro, "select current_person()") == CHECKS_ID

        exp = int(scalar(owner_conn, "select extract(epoch from now())::bigint")) + 60
        with psycopg.connect(READ_DSN, autocommit=True) as ro, \
                with_token(ro, sign(f"v1.{kid}.bizdata-checks.{exp}", secret)):
            assert scalar(ro, "select current_person()") == CHECKS_ID


# --------------------------------------------------------------------------------- AC-3


def test_definer_functions_the_read_role_can_execute(owner_conn):
    """AC-3: the SECURITY DEFINER functions mcp_readonly can execute, in any schema, are
    exactly verify_caller, current_person, firm_coverage_weeks and client_payment_days, with
    the intended owners; none returns bytea in any column; each pins search_path to public,
    pg_temp; none is executable by PUBLIC."""
    rows = owner_conn.execute(
        """
        select p.proname, p.pronamespace::regnamespace::text, r.rolname, p.proconfig,
               p.prorettype = 'bytea'::regtype
                 or 'bytea'::regtype = any(coalesce(p.proallargtypes, p.proargtypes::oid[])),
               exists (
                   select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                   where a.grantee = 0 and a.privilege_type = 'EXECUTE'
               )
        from pg_proc p
        join pg_roles r on r.oid = p.proowner
        where p.prosecdef and has_function_privilege('mcp_readonly', p.oid, 'EXECUTE')
        """
    ).fetchall()
    found = {name: (schema, owner, config, bytea, public) for name, schema, owner, config, bytea, public in rows}
    assert len(rows) == len(found) and set(found) == set(DEFINER_OWNERS), sorted(found)
    for name, (schema, owner, config, bytea, public) in found.items():
        assert schema == "public", name
        assert owner == DEFINER_OWNERS[name], name
        assert config == SEARCH_PATH, name
        assert bytea is False, f"{name} has a bytea in or out"
        assert public is False, f"{name} is executable by PUBLIC"


@pytest.mark.parametrize("role", ["caller_verifier", "scope_definer"])
def test_definer_roles_cannot_log_in_or_skip_policies(owner_conn, role):
    """AC-3: both definer roles are NOLOGIN, not superuser, not BYPASSRLS."""
    row = owner_conn.execute(
        "select rolcanlogin, rolsuper, rolbypassrls from pg_roles where rolname = %s", (role,)
    ).fetchone()
    assert row == (False, False, False)


def test_nobody_else_is_the_verifier(owner_conn):
    """AC-3: neither mcp_readonly nor scope_definer is a member of caller_verifier, and the
    only member at all, if any, is the database owner (on aws, the master)."""
    for role in NON_OWNERS:
        assert scalar(owner_conn, "select pg_has_role(%s, 'caller_verifier', 'MEMBER')", (role,)) is False, role
    members = column(
        owner_conn,
        "select m.member::regrole::text from pg_auth_members m where m.roleid = 'caller_verifier'::regrole",
    )
    assert set(members) <= {scalar(owner_conn, "select current_user")}, members


def test_the_verifier_owns_only_the_verifier(owner_conn):
    """AC-3: caller_verifier owns verify_caller and current_person and no other function,
    relation, schema or type."""
    owned = column(
        owner_conn,
        "select oid::regprocedure::text from pg_proc where proowner = 'caller_verifier'::regrole order by 1",
    )
    assert owned == ["current_person()", "verify_caller(text)"]
    for catalog, owner_column in (("pg_class", "relowner"), ("pg_namespace", "nspowner"), ("pg_type", "typowner")):
        count = scalar(owner_conn, f"select count(*) from {catalog} where {owner_column} = 'caller_verifier'::regrole")
        assert count == 0, catalog


def test_the_verifier_is_the_only_grantee_in_caller_auth(owner_conn):
    """AC-3: every grant on caller_auth, on caller_keys and its columns, and on every
    function in caller_auth goes to the owner or to caller_verifier; and no default
    privileges are set for the schema."""
    allowed = {scalar(owner_conn, "select current_user"), "caller_verifier"}
    grantees = set(column(
        owner_conn,
        f"""
        select a.grantee::regrole::text from pg_namespace n,
               aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a where n.nspname = '{SCHEMA}'
        union
        select a.grantee::regrole::text from pg_class c,
               aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
        where c.relnamespace = '{SCHEMA}'::regnamespace
        union
        select a.grantee::regrole::text from pg_attribute t, aclexplode(t.attacl) a
        where t.attrelid = '{KEYS}'::regclass and t.attacl is not null
        union
        select a.grantee::regrole::text from pg_proc p,
               aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        where p.pronamespace = '{SCHEMA}'::regnamespace
        """,
    ))
    assert grantees <= allowed, grantees - allowed
    assert "caller_verifier" in grantees
    assert scalar(
        owner_conn, "select count(*) from pg_default_acl where defaclnamespace = %s::regnamespace", (SCHEMA,)
    ) == 0
