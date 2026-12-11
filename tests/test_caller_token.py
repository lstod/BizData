"""AC-4, AC-5 and AC-11: only a token Postgres verifies is a caller.

Before round 3 the policies trusted ``app.person_id``, and any session holding the read role's
password could set it to anyone. AC-4 sets exactly that, by hand, every way a session can
(session-level, transaction-local, and through PGOPTIONS at connect, which is how the owner's
psql checks used to do it), to a partner who leads engagements and to both service ids, and
expects nothing back from any scoped table, view, definer function or read tool. This file is
the one place that still writes the old setting, and it does so only to show it is ignored.

AC-5 is every way a token can be wrong, each against every scoped table and view. Each case is
correctly formed except for the one thing it tests, and wherever a tag can be right it is,
signed with whatever key the case needs, so a refusal is the database rejecting that one
thing and not an incidental bad tag. AC-11 is rotation: two keys live at once, then either
one retired by giving it a past not_after.

Keys beyond the dev key are inserted as the owner for one test and deleted after it. The dev
key's own not_after is touched once, and set back to null (what every local seed leaves it)
whatever happens.
"""

from __future__ import annotations

import os
from contextlib import ExitStack
from typing import Callable

import psycopg
import pytest

from conftest import (
    CEVAL_ID,
    CHECKS,
    CHECKS_ID,
    DEFINER_FUNCTIONS,
    READ_DSN,
    SCOPED_TABLES,
    VIEWS,
    access_sets,
    as_caller,
    assert_nothing_back,
    caller_key,
    column,
    dev_signed,
    scalar,
    sign,
    with_token,
)
from server import signer

OLD_SETTING = "app.person_id"
SOURCES = (*SCOPED_TABLES, *VIEWS, *(f"{fn}()" for fn in DEFINER_FUNCTIONS))

OTHER = ("test-ac5-other", bytes(range(100, 132)))
RETIRED = ("test-ac5-retired", bytes(range(132, 164)))
NOT_YET = ("test-ac5-not-yet", bytes(range(164, 196)))


def counts(conn: psycopg.Connection) -> dict[str, int]:
    return {s: scalar(conn, f"select count(*) from {s}") for s in SOURCES}


def nothing() -> dict[str, int]:
    return dict.fromkeys(SOURCES, 0)


@pytest.fixture
def leader(owner_conn) -> int:
    """The first person, by id, who leads an engagement."""
    return scalar(owner_conn, "select min(person_id) from engagement_access where role = 'lead'")


@pytest.fixture
def firm_counts(ro_conn) -> dict[str, int]:
    """What bizdata-checks sees, the positive control every empty answer is measured against."""
    with as_caller(ro_conn, CHECKS):
        control = counts(ro_conn)
    assert all(control.values()), f"empty even as {CHECKS}: {[s for s, n in control.items() if not n]}"
    return control


# --------------------------------------------------------------------------------- AC-4


def test_hand_set_person_id_is_ignored(seeded, leader, firm_counts):
    """AC-4: as mcp_readonly with the old setting written by hand, session-level and
    transaction-local, to a leader's id and to both service ids, and no token, every scoped
    table, view and definer function returns zero rows and current_person() is null. The
    same session with a valid token sees the firm, so the connection itself is not the
    reason for the zeros."""
    with psycopg.connect(READ_DSN, autocommit=True) as conn:
        for person_id in (leader, CHECKS_ID, CEVAL_ID):
            conn.execute("select set_config(%s, %s, false)", (OLD_SETTING, str(person_id)))
            assert scalar(conn, f"select current_setting('{OLD_SETTING}')") == str(person_id)
            assert scalar(conn, "select current_person()") is None, person_id
            assert counts(conn) == nothing(), f"session-level {person_id}"

            with conn.transaction():
                conn.execute("select set_config(%s, %s, true)", (OLD_SETTING, str(person_id)))
                assert counts(conn) == nothing(), f"transaction-local {person_id}"

            with conn.transaction():
                conn.execute("select set_config(%s, %s, true)", (OLD_SETTING, str(person_id)))
                conn.execute("select set_config('app.caller_token', '', true)")
                assert counts(conn) == nothing(), f"transaction-local {person_id}, empty token"

        with as_caller(conn, CHECKS):
            assert counts(conn) == firm_counts


def test_person_id_at_connect_is_ignored_by_every_read_tool(seeded, leader, tools, engagement_id, monkeypatch):
    """AC-4: with PGOPTIONS='-c app.person_id=<leader>' in the environment, which libpq hands
    to every connection the server opens, every read tool with no caller returns the empty
    shape; bizdata-checks, through the same environment, still gets figures."""
    monkeypatch.setenv("PGOPTIONS", f"-c {OLD_SETTING}={leader}")
    with psycopg.connect(READ_DSN, autocommit=True) as conn:
        assert scalar(conn, f"select current_setting('{OLD_SETTING}')") == str(leader)
        assert counts(conn) == nothing()
    assert_nothing_back(tools, None, engagement_id)


# --------------------------------------------------------------------------------- AC-5


def db_now(conn: psycopg.Connection) -> int:
    """The database's clock, in Unix seconds. The boundary cases are a second either side of
    statement_timestamp(), so they are minted against it rather than against this host."""
    return int(scalar(conn, "select floor(extract(epoch from statement_timestamp()))::bigint"))


def _wrong_tag(now: int, index: int) -> str:
    body, tag = dev_signed(CHECKS, now=now).rsplit(".", 1)
    chars = list(tag)
    chars[index] = "A" if chars[index] != "A" else "B"
    return f"{body}.{''.join(chars)}"


def _dev(now_offset: int | str, *, sub: str = CHECKS, version: str = "v1", kid: str = signer.DEV_KID) -> Callable[[int], str]:
    """A case signed with the dev key whose exp is now plus an offset, or a literal."""
    def build(now: int) -> str:
        exp = now + now_offset if isinstance(now_offset, int) else now_offset
        return sign(f"{version}.{kid}.{sub}.{exp}")
    return build


# Each case builds the token to try from the database's now. Every one would verify but for
# the thing it names.
INVALID: dict[str, Callable[[int], str]] = {
    "wrong tag, first character": lambda now: _wrong_tag(now, 0),
    "wrong tag, last character": lambda now: _wrong_tag(now, -1),
    "tag for another key": lambda now: sign(f"v1.{signer.DEV_KID}.{CHECKS}.{now + 60}", OTHER[1]),
    "another key's kid on a dev-key tag": _dev(60, kid=OTHER[0]),
    "expired": lambda now: dev_signed(CHECKS, now=now - 120),
    "expired a second ago": _dev(-1),
    "exp now": _dev(0),
    "exp more than 300 s ahead": _dev(302),
    "unknown kid": _dev(60, kid="nope"),
    "key past not_after": lambda now: sign(f"v1.{RETIRED[0]}.{CHECKS}.{now + 60}", RETIRED[1]),
    "key before not_before": lambda now: sign(f"v1.{NOT_YET[0]}.{CHECKS}.{now + 60}", NOT_YET[1]),
    "unknown sub": _dev(60, sub="nobody"),
    "wrong version": _dev(60, version="v2"),
    "no version": lambda now: sign(f"{signer.DEV_KID}.{CHECKS}.{now + 60}"),
    "six parts, tag right": _dev(60, sub=f"{CHECKS}.x"),
    "six parts, extra after the tag": lambda now: dev_signed(CHECKS, now=now) + ".x",
    "four parts, no tag": lambda now: dev_signed(CHECKS, now=now).rsplit(".", 1)[0],
    "non-numeric exp": lambda now: sign(f"v1.{signer.DEV_KID}.{CHECKS}.{now + 60}x"),
    "exp in exponent form": _dev("2e9"),
    "negative exp": lambda now: sign(f"v1.{signer.DEV_KID}.{CHECKS}.-{now + 60}"),
    "thirteen-digit exp": lambda now: sign(f"v1.{signer.DEV_KID}.{CHECKS}.{now + 60:013d}"),
    "twenty-digit exp": lambda now: sign(f"v1.{signer.DEV_KID}.{CHECKS}.{now + 60:020d}"),
    "padded tag": lambda now: dev_signed(CHECKS, now=now) + "=",
    "42-character tag": lambda now: dev_signed(CHECKS, now=now)[:-1],
    "44-character tag": lambda now: dev_signed(CHECKS, now=now) + "A",
    "non-ASCII sub, signed": _dev(60, sub=f"{CHECKS}\u00e9"),
    "sub with a trailing newline, signed": _dev(60, sub=f"{CHECKS}\n"),
    "leading space": lambda now: " " + dev_signed(CHECKS, now=now),
    "empty string": lambda now: "",
}


@pytest.fixture
def extra_keys(owner_conn):
    """A second live key, one already retired and one not yet live, for this test only."""
    with ExitStack() as stack:
        stack.enter_context(caller_key(owner_conn, *OTHER))
        stack.enter_context(caller_key(owner_conn, *RETIRED, not_after="now() - interval '1 minute'"))
        stack.enter_context(caller_key(owner_conn, *NOT_YET, not_before="now() + interval '1 hour'"))
        yield


def test_the_cases_are_wrong_in_one_way_only(seeded, extra_keys, ro_conn, firm_counts):
    """AC-5's control: the dev key and the second live key both verify a well-formed token,
    and a token just inside the 300 s ceiling verifies, so every refusal below is the one
    thing its case changes."""
    now = db_now(ro_conn)
    for token in (
        dev_signed(CHECKS, now=now),
        sign(f"v1.{OTHER[0]}.{CHECKS}.{now + 60}", OTHER[1]),
        _dev(298)(now),
    ):
        with with_token(ro_conn, token):
            assert scalar(ro_conn, "select current_person()") == CHECKS_ID, token
            assert counts(ro_conn) == firm_counts


@pytest.mark.parametrize("case", sorted(INVALID))
def test_invalid_token_sees_nothing(seeded, extra_keys, ro_conn, case):
    """AC-5: each invalid token gives zero rows from every scoped table, view and definer
    function, null from current_person(), and no row from verify_caller()."""
    token = INVALID[case](db_now(ro_conn))
    with with_token(ro_conn, token):
        assert scalar(ro_conn, "select current_person()") is None
        assert scalar(ro_conn, "select count(*) from verify_caller(%s)", (token,)) == 0
        assert counts(ro_conn) == nothing()


def test_invalid_tokens_stay_refused_on_a_reused_session(seeded, extra_keys, ro_conn):
    """AC-5 on one session: plpgsql switches to a cached generic plan after five calls, so
    every case is tried eight times on the same connection, interleaved with a valid token,
    and must give no row and no error each time."""
    now = db_now(ro_conn)
    tokens = {case: build(now) for case, build in INVALID.items()}
    valid = dev_signed(CHECKS, now=now)
    for _ in range(8):
        for case, token in tokens.items():
            assert scalar(ro_conn, "select count(*) from verify_caller(%s)", (token,)) == 0, case
        assert scalar(ro_conn, "select person_id from verify_caller(%s)", (valid,)) == CHECKS_ID


def test_unset_token_sees_nothing(seeded, extra_keys):
    """AC-5: on a fresh session where app.caller_token was never set, the same."""
    with psycopg.connect(READ_DSN, autocommit=True) as conn:
        assert scalar(conn, "select current_setting('app.caller_token', true)") is None
        assert scalar(conn, "select current_person()") is None
        assert counts(conn) == nothing()


# -------------------------------------------------------------------------------- AC-11


def _engagements(conn: psycopg.Connection, token: str) -> set[int]:
    with with_token(conn, token):
        return set(column(conn, "select id from engagements"))


def test_rotation(owner_conn, ro_conn, partners):
    """AC-11: with the dev key and a second key live at once, tokens from both verify, and a
    partner's and a service's tokens see exactly their engagement_access set under either.
    Retiring either key with a past not_after stops its tokens, and only its tokens."""
    access = access_sets(owner_conn)
    p = partners[0]
    kid, secret = "test-ac11-next", os.urandom(32)

    def tokens(sub: str) -> dict[str, str]:
        exp = db_now(ro_conn) + 60
        return {
            signer.DEV_KID: dev_signed(sub),
            kid: sign(f"v1.{kid}.{sub}.{exp}", secret),
        }

    def seen() -> dict[tuple[str, str], set[int]]:
        return {
            (who, key): _engagements(ro_conn, token)
            for who, sub in (("partner", p.sub), ("service", CHECKS))
            for key, token in tokens(sub).items()
        }

    expected = {"partner": set(access[p.person_id]), "service": set(access[CHECKS_ID])}
    assert expected["partner"] and expected["service"] > expected["partner"]

    with caller_key(owner_conn, kid, secret):
        both = seen()
        assert both == {(who, key): expected[who] for who, key in both}

        owner_conn.execute("update caller_auth.caller_keys set not_after = now() - interval '1 second' where kid = %s", (kid,))
        retired_next = seen()
        owner_conn.execute("update caller_auth.caller_keys set not_after = null where kid = %s", (kid,))

        try:
            owner_conn.execute("update caller_auth.caller_keys set not_after = now() - interval '1 second' where kid = 'dev'")
            retired_dev = seen()
        finally:
            owner_conn.execute("update caller_auth.caller_keys set not_after = null where kid = 'dev'")

    for who in expected:
        assert retired_next[(who, signer.DEV_KID)] == expected[who], who
        assert retired_next[(who, kid)] == set(), who
        assert retired_dev[(who, signer.DEV_KID)] == set(), who
        assert retired_dev[(who, kid)] == expected[who], who
