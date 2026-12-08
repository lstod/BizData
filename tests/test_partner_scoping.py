"""AC-7: a partner sees their own engagements, all of them, and nobody else's.

Two partners who lead at least one engagement each and share none, read from
engagement_access as the owner. For every read tool and every relation that carries an
engagement id, what each partner sees is compared with what the firm sees (bizdata-checks,
same arguments), intersected with that partner's access rows. Equal, rather than merely
contained: a policy that dropped one of a partner's own engagements would pass a subset
check and still be wrong.
"""

from __future__ import annotations

from typing import Any

from conftest import (
    AS_OF,
    CHECKS,
    CHECKS_ID,
    ENGAGEMENT_VIEWS,
    PERIOD,
    PERIOD_START,
    Partner,
    as_caller,
    column,
    error_text,
    payload,
)

WINDOW = {"period_start": PERIOD_START, "period_end": AS_OF}


def _ids(rows: list[dict[str, Any]]) -> set[int]:
    return {r["engagement_id"] for r in rows if r.get("engagement_id") is not None}


def _without_run_id(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "run_id"}


def test_partners_lead_disjoint_engagements(partners):
    """AC-7: the two partners under test each lead something and share no engagement."""
    a, b = partners
    assert a.leads and b.leads
    assert a.leads <= a.engagements and b.leads <= b.engagements
    assert not (a.engagements & b.engagements)


def test_list_engagements(seeded, tools, partners):
    """AC-7: list_engagements returns exactly the partner's engagements live in the
    period, and the portfolio block counts only those."""
    firm = payload(tools.call(CHECKS, "list_engagements", as_of_date=AS_OF, limit=100))
    assert firm["next_cursor"] is None
    firm_ids = _ids(firm["engagements"])

    seen: dict[int, set[int]] = {}
    for p in partners:
        body = payload(tools.call(p.sub, "list_engagements", as_of_date=AS_OF, limit=100))
        got = _ids(body["engagements"])
        assert body["next_cursor"] is None
        assert got == p.engagements & firm_ids, f"partner {p.person_id}"
        assert got, f"partner {p.person_id} has no engagement live in {PERIOD}; pick another"
        assert body["total_count"] == len(got)
        seen[p.person_id] = got

        active = payload(tools.call(
            p.sub, "list_engagements", as_of_date=AS_OF, status="active", limit=100, include_portfolio=True,
        ))
        if active["portfolio"] is not None:
            assert active["portfolio"]["engagements_active"] == active["total_count"]

    a, b = partners
    assert not (seen[a.person_id] & seen[b.person_id])


def test_get_time_summary(owner_conn, tools, partners):
    """AC-7: get_time_summary rows cover exactly the partner's engagements, the people on
    them, and an engagement_ids argument naming the other partner's work returns nothing."""
    for mode in ("engagement", "engagement,week"):
        firm = payload(tools.call(CHECKS, "get_time_summary", **WINDOW, group_by=mode))
        firm_ids = _ids(firm["rows"])
        assert firm_ids
        for p in partners:
            body = payload(tools.call(p.sub, "get_time_summary", **WINDOW, group_by=mode))
            assert _ids(body["rows"]) == p.engagements & firm_ids, f"partner {p.person_id}, {mode}"
            # Coverage is firm-wide by design; scoping must not move it.
            assert body["data_completeness"] == firm["data_completeness"]

    for p in partners:
        expected_people = set(column(
            owner_conn,
            "select distinct person_id from time_entries "
            "where engagement_id = any(%s) and entry_date between %s::date and %s::date",
            (sorted(p.engagements), PERIOD_START, AS_OF),
        ))
        body = payload(tools.call(p.sub, "get_time_summary", **WINDOW, group_by="person"))
        assert {r["person_id"] for r in body["rows"]} == expected_people, f"partner {p.person_id}"

    a, b = partners
    widened = payload(tools.call(a.sub, "get_time_summary", **WINDOW, engagement_ids=sorted(b.engagements)))
    assert widened["rows"] == [] and widened["total_count"] == 0
    assert widened["data_quality"]["entry_count"] == 0


def _single_engagement_calls(eids: list[int]) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    for eid in eids:
        calls.append(("get_engagement_burn", {"engagement_id": eid, "as_of_date": AS_OF}))
        calls.append(("get_financials", {"engagement_id": eid, "period": PERIOD}))
    return calls


def _candidates(tools, partners: list[Partner]) -> list[int]:
    """Both partners' live engagements and a few belonging to neither."""
    firm = payload(tools.call(CHECKS, "list_engagements", as_of_date=AS_OF, limit=100))
    live = sorted(_ids(firm["engagements"]))
    mine = set().union(*(p.engagements for p in partners))
    others = [e for e in live if e not in mine][:4]
    return sorted((mine & set(live)) | set(others))


def test_single_engagement_tools(seeded, tools, partners):
    """AC-7: get_engagement_burn and get_financials answer a partner for their own
    engagements and refuse, as not found, every other."""
    eids = _candidates(tools, partners)
    calls = _single_engagement_calls(eids)
    firm = tools.run(CHECKS, calls)
    assert not any(r.is_error for r in firm), "the firm cannot read a live engagement"

    for p in partners:
        results = tools.run(p.sub, calls)
        for (name, arguments), result in zip(calls, results):
            eid = arguments["engagement_id"]
            if eid in p.engagements:
                payload(result)
            else:
                assert result.is_error, f"partner {p.person_id} read {name} for engagement {eid}"
                assert f"for engagement {eid}" in error_text(result)
                assert result.structured_content is None


def test_single_engagement_figures_match_the_firm(seeded, tools, partners):
    """AC-7 with AC-18: for a partner's own engagements, burn and financials are the same
    figures the firm sees. Scoping changes who can ask, never the answer."""
    for p in partners:
        firm_view = payload(tools.call(CHECKS, "list_engagements", as_of_date=AS_OF, limit=100))
        eids = sorted(p.engagements & _ids(firm_view["engagements"]))
        calls = _single_engagement_calls(eids)
        firm = tools.run(CHECKS, calls)
        mine = tools.run(p.sub, calls)
        for (name, arguments), f, m in zip(calls, firm, mine):
            assert _without_run_id(payload(m)) == _without_run_id(payload(f)), (
                f"{name}({arguments}) as partner {p.person_id} differs from the firm's"
            )


def test_views_and_tables(owner_conn, ro_conn, partners):
    """AC-7: in every view and table carrying an engagement id, each partner sees exactly
    their engagement_access set (intersected with what exists there), and the two partners'
    sets are disjoint."""
    bearing = set(column(
        owner_conn,
        "select table_name from information_schema.columns "
        "where table_schema = 'public' and column_name = 'engagement_id'",
    ))
    views = set(column(owner_conn, "select viewname from pg_views where schemaname = 'public'"))
    assert bearing & views == set(ENGAGEMENT_VIEWS)

    sources = {name: "engagement_id" for name in bearing}
    sources["engagements"] = "id"

    def seen(person_id: int, relation: str, key: str) -> set[int]:
        with as_caller(ro_conn, person_id):
            return set(column(ro_conn, f"select distinct {key} from {relation}"))

    for relation, key in sorted(sources.items()):
        firm = seen(CHECKS_ID, relation, key)
        assert firm, f"{relation} is empty even as {CHECKS}"
        per_partner = {}
        for p in partners:
            got = seen(p.person_id, relation, key)
            if relation == "engagement_access":
                # The access rows themselves: the caller's own and nobody else's.
                assert got == p.engagements, relation
            assert got == p.engagements & firm, f"partner {p.person_id} in {relation}"
            per_partner[p.person_id] = got
        a, b = partners
        assert not (per_partner[a.person_id] & per_partner[b.person_id]), relation

    for p in partners:
        assert seen(p.person_id, "engagements", "id") == p.engagements
