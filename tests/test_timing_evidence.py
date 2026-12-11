"""The timing evidence says what it was asked to say, and was taken on a quiet machine.

docs/evidence/caller-token-timing.json is generated once, by scripts/time_caller.py, and
committed. This checks its shape against AC-15 rather than re-measuring anything: both arms,
every measurement for both callers, enough runs, and a recorded opening load for every block
that is either within the quiet rule or marked as the repeat the rule allows. Skipped when the
file is absent, so the suite runs before the timings have been taken.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

EVIDENCE = Path(__file__).resolve().parents[1] / "docs" / "evidence" / "caller-token-timing.json"
TOOLS = ("list_engagements", "get_engagement_burn", "get_time_summary", "get_financials")
CALLERS = ("partner", "service")
STEPS = ("begin", "caller", "query", "commit", "total")

pytestmark = pytest.mark.skipif(not EVIDENCE.exists(), reason="timings not taken yet")


@pytest.fixture(scope="module")
def evidence() -> dict:
    return json.loads(EVIDENCE.read_text())


def test_provenance(evidence: dict) -> None:
    for key in ("generated_at", "machine", "postgres_version", "commits", "method", "aurora_formula"):
        assert evidence.get(key), key
    assert evidence["commits"]["main"] and evidence["commits"]["branch"]
    assert "Not measured" in evidence["aurora_formula"]


def test_every_measurement_for_both_arms_and_callers(evidence: dict) -> None:
    results = evidence["results"]
    wanted = [f"steps/{c}/{s}" for c in CALLERS for s in STEPS]
    wanted += [f"{k}/{c}" for k in ("verify_roundtrip", "verify_per_call", "scoped_query") for c in CALLERS]
    wanted += [f"tools/{t}/{c}" for t in TOOLS for c in CALLERS]
    for key in wanted:
        assert key in results, key
        for arm in ("main", "branch"):
            entry = results[key][arm]
            assert entry["median_us"] >= 0 and entry["p95_us"] >= entry["median_us"], (key, arm)
            if key.startswith("tools/"):
                assert entry["n"] >= 200, (key, arm, entry["n"])
            elif key.startswith("verify_per_call/"):
                # Each sample is the mean of a 20,000-call series; the 1,000-run per-call
                # figure is verification_shipped_same_harness (AC-15 as amended).
                assert entry["n"] >= 30 and entry["warmup"] >= 1, (key, arm, entry)
            else:
                assert entry["n"] >= 1000, (key, arm, entry["n"])
    assert "20000" in evidence["method"]["verify_per_call"]


def test_calls_per_query_counted(evidence: dict) -> None:
    counts = evidence["calls_per_query"]
    for tool in TOOLS:
        for c in CALLERS:
            entry = counts[f"{tool}/{c}"]
            assert entry["db_queries"] >= 1 and entry["current_person_calls"] >= 1, (tool, c, entry)


def test_sql_functions_timed_against_the_shipped_ones(evidence: dict) -> None:
    """The as-built sql-language pair, not shipped, against the shipped plpgsql pair under the
    same harness, so the reason for the language is a measurement in the file."""
    results = evidence["results"]
    before = results["verification_before_sql"]
    shipped = results["verification_shipped_same_harness"]
    assert before["shipped"] is False and shipped["shipped"] is True
    for entry in (before, shipped):
        assert entry["n"] >= 1000 and entry["warmup"] >= 1, entry
        assert 0 <= entry["min_us"] <= entry["median_us"] <= entry["p95_us"] <= entry["max_us"], entry
    assert evidence["commits"]["verification_before_sql"]
    assert "not shipped" in evidence["method"]["verification_before_sql"]


def test_every_block_quiet_or_a_recorded_repeat(evidence: dict) -> None:
    blocks = evidence["load"]["blocks"]
    assert {b["arm"] for b in blocks} == {
        "main", "branch", "verification_before_sql", "verification_shipped_same_harness"}
    rule = evidence["method"]["quiet_rule"]
    load_max = float(rule.split("<=")[1].split()[0])
    for block in blocks:
        assert len(block["load_start"]) == 3 and len(block["load_end"]) == 3
        assert block["load_start"][0] <= load_max or block["repeat"], block
