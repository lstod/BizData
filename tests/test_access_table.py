"""AC-1: the access rows are the generator's staffing, and the principals are its people.

Expected values come from two places on purpose. ``generate(42)`` says what seed.py was
handed; the builder's assignments say what the staffing actually was. A bug in how the
generator turns assignments into rows would agree with itself in the first comparison and
fail the second.
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache

from conftest import CEVAL, CEVAL_ID, CHECKS, CHECKS_ID, PERIOD, SEED
from generator import SERVICE_PRINCIPALS, Portfolio, _Builder, generate


@lru_cache(maxsize=1)
def _portfolio() -> Portfolio:
    return generate(SEED, PERIOD)


@lru_cache(maxsize=1)
def _staffing() -> tuple[set[tuple[int, int]], dict[int, int], int, int]:
    builder = _Builder(SEED, PERIOD)
    builder.run()
    pairs = {(a.person_id, a.engagement_id) for a in builder.assignments}
    # _build_assignments appends each engagement's lead before its team.
    leads: dict[int, int] = {}
    for a in builder.assignments:
        leads.setdefault(a.engagement_id, a.person_id)
    return pairs, leads, len(builder.engagements), len(builder.people)


def test_engagement_access_matches_generate(owner_conn):
    """AC-1: engagement_access holds exactly the rows generate(42) produced."""
    loaded = set(owner_conn.execute("select person_id, engagement_id, role from engagement_access").fetchall())
    expected = set(_portfolio().access)
    assert loaded == expected, (
        f"{len(loaded - expected)} unexpected, {len(expected - loaded)} missing"
    )


def test_engagement_access_follows_the_staffing(owner_conn):
    """AC-1: one lead per staffed engagement, a staff row per other staffed (person,
    engagement), and a service row per engagement for each service principal."""
    pairs, leads, n_engagements, _ = _staffing()
    rows = owner_conn.execute("select person_id, engagement_id, role from engagement_access").fetchall()
    by_role = Counter(role for _, _, role in rows)

    lead_rows = {(p, e) for p, e, role in rows if role == "lead"}
    assert lead_rows == {(p, e) for e, p in leads.items()}, "lead rows are not each engagement's first assignment"
    assert Counter(e for _, e in lead_rows) == Counter(leads.keys()), "an engagement has more or fewer than one lead"

    staff_rows = {(p, e) for p, e, role in rows if role == "staff"}
    assert staff_rows == pairs - lead_rows
    assert by_role["staff"] == len(pairs) - len(leads)

    service_rows = {(p, e) for p, e, role in rows if role == "service"}
    engagement_ids = set(row[0] for row in owner_conn.execute("select id from engagements").fetchall())
    assert len(engagement_ids) == n_engagements
    assert service_rows == {(pid, e) for _, pid in SERVICE_PRINCIPALS for e in engagement_ids}
    assert by_role["service"] == len(SERVICE_PRINCIPALS) * n_engagements
    assert set(by_role) == {"lead", "staff", "service"}


def test_principal_map(owner_conn):
    """AC-1: principal_map holds one person-<id> row per person plus the two services."""
    _, _, _, n_people = _staffing()
    rows = set(owner_conn.execute("select sub, person_id, kind from principal_map").fetchall())
    people = {r[0] for r in owner_conn.execute("select id from people").fetchall()}

    persons = {r for r in rows if r[2] == "person"}
    assert persons == {(f"person-{pid}", pid, "person") for pid in people}
    assert len(persons) == n_people

    services = {r for r in rows if r[2] == "service"}
    assert services == {(CEVAL, CEVAL_ID, "service"), (CHECKS, CHECKS_ID, "service")}
    assert rows == set(_portfolio().principals)
