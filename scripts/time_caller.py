#!/usr/bin/env python3
"""What verifying the caller in Postgres adds to a query, measured against main.

    python scripts/time_caller.py --main-root /tmp/bizdata-r3-main --main-commit cbfdde2 \\
        --out docs/evidence/caller-token-timing.json

Two trees, two databases on the same local Postgres: main's tree seeded into ``bizdata_main``
and this one into ``bizdata``, both seed 42. Each measurement block runs in a subprocess of its
own with that tree first on ``sys.path``, because the two trees are both a package called
``server`` and one process can only import one of them. Blocks alternate main, branch, main,
branch, so whatever the machine does over the run lands on both arms rather than on one.

What is timed, per arm, as a partner and as the service caller:

- **The four steps** the Data API makes per query, as four separate round trips over TCP to
  the container: ``begin``, the caller statement (``CALLER_SQL``), a scoped query, ``commit``.
  This is the local stand-in for the four HTTPS calls; it says what each step costs the
  database plus one loopback round trip, not what the Data API adds on top.
- **Verification alone:** the caller function evaluated per row over a generated series
  (server-side cost per call, with the series' own cost subtracted), and the same expression
  as a round trip of its own. On main the expression is the setting read it replaces, taken
  from main's own policy in ``pg_policies``.
- **A scoped query** over every scoped time entry, where a per-row verification would show
  up as orders of magnitude rather than microseconds.
- **The four main tools** in-process through ``Client(mcp)``, as round 2's figures were taken.

Statements are never server-side prepared (``prepare_threshold=None``): the Data API does not
prepare, and a prepared caller statement would time a path production never takes. One
connection serves each step block, so connection set-up, which differs between psycopg and the
Data API, is outside every figure.

**Quiet machine.** A block starts only when the one-minute load average is at or below
``--load-max`` (polling, up to ``--load-wait`` seconds). A block whose closing load is above
``--load-repeat`` is run once more and both are kept; the repeat is marked. Every block records
its opening and closing load averages.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED, PERIOD = 42, "2026-08"
AS_OF, P_START, P_END = "2026-08-31", "2026-08-01", "2026-08-31"
SERVICE = "ceval-reviewer"
TOOLS = ("list_engagements", "get_engagement_burn", "get_time_summary", "get_financials")
STEP_QUERY = "select id, name, status from engagements order by id"
SCOPED_QUERY = "select count(*), sum(hours) from time_entries"
SERIES = 20000

AURORA_FORMULA = (
    "Not measured: no AWS credentials, and Aurora and the Data API were out of scope. The branch "
    "makes the same 4 Data API calls per query as round 2 (begin, the caller statement, the query, "
    "commit), so its added cost per query on Aurora is the verification time: the caller "
    "statement's extra work plus the current_person() evaluations inside the query's policies. "
    "Against an unscoped single call, scoping costs 3 extra Data API round trips plus that "
    "verification time. No Data API latency figure was measured here."
)


def loadavg() -> list[float]:
    return [round(x, 2) for x in os.getloadavg()]


def plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def stats(samples_ns: list[int], warmup: int) -> dict[str, Any]:
    us = sorted(s / 1000 for s in samples_ns)
    if not us:
        return {"n": 0}
    p95 = us[min(len(us) - 1, int(round(0.95 * (len(us) - 1))))]
    return {
        "n": len(us), "warmup": warmup,
        "median_us": round(statistics.median(us), 1), "p95_us": round(p95, 1),
        "mean_us": round(statistics.fmean(us), 1), "min_us": round(us[0], 1), "max_us": round(us[-1], 1),
    }


# ----------------------------------------------------------------------------- worker side


def worker(args: argparse.Namespace) -> int:
    """One block for one tree, printed as JSON of raw samples. Runs with --root first on sys.path."""
    root = Path(args.root).resolve()
    for name in ("BIZDATA_AUTH", "BIZDATA_DB_BACKEND", "BIZDATA_DEV_PRINCIPAL", "PGOPTIONS"):
        os.environ.pop(name, None)
    read = f"postgresql://mcp_readonly:mcp_readonly@localhost:5433/{args.database}"
    os.environ["BIZDATA_READ_DSN"] = read
    sys.path.insert(0, str(root))

    import psycopg

    from server import db

    tokened = "caller_token" in db.placeholders(db.CALLER_SQL)
    callers = json.loads(args.callers)
    out: dict[str, Any] = {"tokened": tokened, "samples": {}}

    def bind(sub: str) -> dict[str, str]:
        if tokened:
            from server import signer
            return {"caller_token": signer.dev_token(sub)}
        return {"caller_sub": sub}

    caller_sql = db.to_pyformat(db.CALLER_SQL)

    def connect() -> Any:
        conn = psycopg.connect(read, autocommit=True, prepare_threshold=None)
        conn.execute("set jit = off")
        conn.execute("set time zone 'UTC'")
        return conn

    # The expression each tree's root policy compares against, taken from that database's own
    # catalog rather than written here, so main's arm times exactly what main's policies run.
    with connect() as conn:
        qual = conn.execute(
            "select qual from pg_policies where tablename = 'engagement_access' and policyname = 'scope_by_caller'"
        ).fetchone()[0]
    verify_expr = qual[1:-1].split("person_id = ", 1)[1].strip()
    # The branch's policy wraps the call in a scalar sub-select so it runs once per query;
    # timed per call, the sub-select would run once and hide the cost being measured.
    if wrapped := re.fullmatch(r"\(\s*SELECT (.+) AS \w+\)", verify_expr):
        verify_expr = wrapped.group(1)
    out["verify_expr"] = verify_expr

    for label, sub in callers.items():
        if "steps" in args.what:
            names = ("begin", "caller", "query", "commit", "total")
            samples: dict[str, list[int]] = {k: [] for k in names}
            with connect() as conn:
                for i in range(args.warmup + args.n):
                    params = bind(sub)
                    t0 = time.perf_counter_ns()
                    conn.execute("begin")
                    t1 = time.perf_counter_ns()
                    row = conn.execute(caller_sql, params).fetchone()
                    t2 = time.perf_counter_ns()
                    conn.execute(STEP_QUERY).fetchall()
                    t3 = time.perf_counter_ns()
                    conn.execute("commit")
                    t4 = time.perf_counter_ns()
                    if i == 0 and (row is None or row[0] in (None, "")):
                        raise SystemExit(f"{sub} did not resolve in {root}")
                    if i >= args.warmup:
                        for k, v in zip(names, (t1 - t0, t2 - t1, t3 - t2, t4 - t3, t4 - t0)):
                            samples[k].append(v)
            out["samples"][f"steps/{label}"] = samples

        if "verify" in args.what:
            with connect() as conn:
                conn.execute("begin")
                conn.execute(caller_sql, bind(sub)).fetchone()
                rt: list[int] = []
                for i in range(args.warmup + args.n):
                    t0 = time.perf_counter_ns()
                    conn.execute(f"select {verify_expr}").fetchone()
                    if i >= args.warmup:
                        rt.append(time.perf_counter_ns() - t0)
                per_call: list[int] = []
                # Without a reference to g the planner makes the filter a One-Time Filter and
                # evaluates the expression once for the whole series.
                with_fn = (f"select count(*) from generate_series(1, {SERIES}) g "
                           f"where (case when g > 0 then {verify_expr} end) is not null")
                bare = (f"select count(*) from generate_series(1, {SERIES}) g "
                        f"where (case when g > 0 then 1 end) is not null")
                for i in range(3 + args.series_reps):
                    t0 = time.perf_counter_ns()
                    n = conn.execute(with_fn).fetchone()[0]
                    t1 = time.perf_counter_ns()
                    conn.execute(bare).fetchone()
                    t2 = time.perf_counter_ns()
                    if n != SERIES:
                        raise SystemExit(f"{verify_expr} was null for {sub} in {root}")
                    if i >= 3:
                        per_call.append(max(0, ((t1 - t0) - (t2 - t1)) // SERIES))
                conn.execute("commit")
            out["samples"][f"verify_roundtrip/{label}"] = rt
            out["samples"][f"verify_per_call/{label}"] = per_call

        if "scoped" in args.what:
            with connect() as conn:
                sq: list[int] = []
                for i in range(args.warmup + args.n):
                    conn.execute("begin")
                    conn.execute(caller_sql, bind(sub)).fetchone()
                    t0 = time.perf_counter_ns()
                    conn.execute(SCOPED_QUERY).fetchone()
                    t1 = time.perf_counter_ns()
                    conn.execute("commit")
                    if i >= args.warmup:
                        sq.append(t1 - t0)
            out["samples"][f"scoped_query/{label}"] = sq

    if "tools" in args.what:
        from mcp import Client

        from server import toollog
        from server.app import mcp

        toollog.logger.handlers.clear()
        toollog.logger.propagate = False
        tool_args = json.loads(args.tool_args)

        async def run_tools(sub: str) -> dict[str, list[int]]:
            os.environ["BIZDATA_DEV_PRINCIPAL"] = sub
            db._backend = None
            res: dict[str, list[int]] = {t: [] for t in TOOLS}
            async with Client(mcp) as client:
                for tool in TOOLS:
                    for i in range(args.tool_warmup + args.tool_n):
                        t0 = time.perf_counter_ns()
                        r = await client.call_tool(tool, {"run_id": "timing", **tool_args[tool]})
                        t1 = time.perf_counter_ns()
                        if r.is_error:
                            raise SystemExit(f"{tool} failed for {sub}: {r.content}")
                        if i >= args.tool_warmup:
                            res[tool].append(t1 - t0)
            return res

        for label, sub in callers.items():
            for tool, s in asyncio.run(run_tools(sub)).items():
                out["samples"][f"tools/{tool}/{label}"] = s

    json.dump(out, sys.stdout)
    return 0


# ----------------------------------------------------------------------------- parent side


def sh(cmd: list[str], **kw: Any) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw).stdout.strip()


def wait_quiet(load_max: float, wait_s: int) -> tuple[list[float], float]:
    started = time.monotonic()
    while True:
        load = loadavg()
        if load[0] <= load_max or time.monotonic() - started > wait_s:
            return load, round(time.monotonic() - started, 1)
        time.sleep(15)


def verification_per_call(owner_dsn: str, token: str, bodies: list[str], n: int, warmup: int,
                          rows: int) -> list[float]:
    """current_person() per call in nanoseconds, timed per row over ``rows`` rows minus the
    same loop without it, on the owner connection inside a transaction that is rolled back.
    ``bodies`` are function definitions installed first, inside that transaction, so an
    implementation that is not shipped can be timed under the same harness and never left
    behind."""
    import psycopg

    with_fn = (f"select count(*) from generate_series(1, {rows}) g "
               f"where (case when g > 0 then current_person() end) is not null")
    bare = (f"select count(*) from generate_series(1, {rows}) g "
            f"where (case when g > 0 then 1 end) is not null")
    out: list[float] = []
    with psycopg.connect(owner_dsn, autocommit=True, prepare_threshold=None) as conn:
        conn.execute("set jit = off")
        conn.execute("begin")
        try:
            for body in bodies:
                conn.execute(body)
            conn.execute("select set_config('app.caller_token', %s, true)", (token,))
            if conn.execute("select current_person()").fetchone()[0] is None:
                raise SystemExit("the token did not verify under the verification harness")
            for i in range(warmup + n):
                t0 = time.perf_counter_ns()
                conn.execute(with_fn).fetchone()
                t1 = time.perf_counter_ns()
                conn.execute(bare).fetchone()
                t2 = time.perf_counter_ns()
                if i >= warmup:
                    out.append(max(0.0, ((t1 - t0) - (t2 - t1)) / rows))
            if conn.execute("select current_person()").fetchone()[0] is None:
                raise SystemExit("the token expired during the verification harness; lower --before-n")
        finally:
            conn.execute("rollback")
    return out


def calls_per_query(branch_root: Path, database: str, callers: dict[str, str], tool_args: dict) -> dict:
    """current_person() and verify_caller() evaluations per db.query(), per tool, from the
    statistics collector, with function tracking switched on for mcp_readonly in this database
    only for the duration and reset afterwards. Taken after the timing blocks, so the timings
    ran without it."""
    import psycopg

    owner = f"postgresql://bizdata:bizdata@localhost:5433/{database}"
    code = r"""
import asyncio, json, os, sys
sys.path.insert(0, sys.argv[1])
os.environ["BIZDATA_READ_DSN"] = sys.argv[2]
for n in ("BIZDATA_AUTH", "BIZDATA_DB_BACKEND", "PGOPTIONS"):
    os.environ.pop(n, None)
from mcp import Client
from server import db, toollog
from server.app import mcp
toollog.logger.handlers.clear(); toollog.logger.propagate = False
count = {"q": 0}
real = db.query
def counting(*a, **k):
    count["q"] += 1
    return real(*a, **k)
db.query = counting
os.environ["BIZDATA_DEV_PRINCIPAL"] = sys.argv[3]
async def go():
    async with Client(mcp) as c:
        r = await c.call_tool(sys.argv[4], {"run_id": "count", **json.loads(sys.argv[5])})
        assert not r.is_error, r.content
asyncio.run(go())
print(count["q"])
"""
    out: dict[str, Any] = {}
    stat = (
        "select coalesce(sum(calls) filter (where funcname = 'current_person'), 0), "
        "coalesce(sum(calls) filter (where funcname = 'verify_caller'), 0) "
        "from pg_stat_user_functions where schemaname = 'public'"
    )
    with psycopg.connect(owner, autocommit=True) as conn:
        conn.execute(f"alter role mcp_readonly in database {database} set track_functions = 'all'")
        try:
            for label, sub in callers.items():
                for tool in TOOLS:
                    conn.execute("select pg_stat_clear_snapshot()")
                    before = conn.execute(stat).fetchone()
                    queries = int(sh([sys.executable, "-c", code, str(branch_root),
                                      f"postgresql://mcp_readonly:mcp_readonly@localhost:5433/{database}",
                                      sub, tool, json.dumps(tool_args[tool])]).splitlines()[-1])
                    after = before
                    for _ in range(20):
                        time.sleep(0.5)
                        conn.execute("select pg_stat_clear_snapshot()")
                        after = conn.execute(stat).fetchone()
                        if after != before:
                            break
                    cp, vc = after[0] - before[0], after[1] - before[1]
                    out[f"{tool}/{label}"] = {
                        "db_queries": queries, "current_person_calls": cp, "verify_caller_calls": vc,
                        "current_person_per_query": round(cp / queries, 2) if queries else None,
                    }
        finally:
            conn.execute(f"alter role mcp_readonly in database {database} reset track_functions")
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--root")
    p.add_argument("--database")
    p.add_argument("--what", default="steps,verify,scoped,tools")
    p.add_argument("--callers")
    p.add_argument("--tool-args")
    p.add_argument("--main-root", type=Path)
    p.add_argument("--main-commit")
    p.add_argument("--main-database", default="bizdata_main")
    p.add_argument("--branch-database", default="bizdata")
    p.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "evidence" / "caller-token-timing.json")
    p.add_argument("--n", type=int, default=500, help="timed runs per block for steps, verification, scoped query")
    p.add_argument("--warmup", type=int, default=50)
    p.add_argument("--series-reps", type=int, default=15)
    p.add_argument("--tool-n", type=int, default=100, help="timed runs per block per tool")
    p.add_argument("--tool-warmup", type=int, default=10)
    p.add_argument("--rounds", type=int, default=2, help="main/branch block pairs")
    p.add_argument("--load-max", type=float, default=4.0)
    p.add_argument("--load-repeat", type=float, default=6.0)
    p.add_argument("--load-wait", type=int, default=1800)
    p.add_argument("--skip-seed", action="store_true")
    p.add_argument("--before-commit", default="fe40d36",
                   help="commit whose db/caller.sql holds the as-built sql-language functions")
    p.add_argument("--before-n", type=int, default=1000)
    p.add_argument("--before-warmup", type=int, default=50)
    p.add_argument("--before-rows", type=int, default=200)
    args = p.parse_args(argv)
    if args.worker:
        return worker(args)

    import psycopg

    arms = {
        "main": (args.main_root.resolve(), args.main_database),
        "branch": (REPO_ROOT, args.branch_database),
    }
    if not args.skip_seed:
        for arm, (root, database) in arms.items():
            sh([sys.executable, str(root / "scripts" / "seed.py"), "--seed", str(SEED), "--period", PERIOD,
                "--dsn", f"postgresql://bizdata:bizdata@localhost:5433/{database}", "--backend", "local"])

    owner = f"postgresql://bizdata:bizdata@localhost:5433/{args.branch_database}"
    with psycopg.connect(owner, autocommit=True) as conn:
        version = conn.execute("select version()").fetchone()[0]
        # The partner who leads the most engagements, so the partner arm reads a real slice.
        partner, engagement = conn.execute(
            """
            select a.person_id, min(a.engagement_id) filter (where a.role = 'lead')
            from engagement_access a join people p on p.id = a.person_id
            where p.role = 'partner'
            group by a.person_id having bool_or(a.role = 'lead')
            order by count(*) desc, a.person_id limit 1
            """
        ).fetchone()
    callers = {"partner": f"person-{partner}", "service": SERVICE}
    tool_args = {
        "list_engagements": {"as_of_date": AS_OF, "include_portfolio": True, "limit": 100},
        "get_engagement_burn": {"engagement_id": engagement, "as_of_date": AS_OF},
        "get_time_summary": {"period_start": P_START, "period_end": P_END, "group_by": "engagement"},
        "get_financials": {"engagement_id": engagement, "period": PERIOD},
    }

    blocks: list[dict[str, Any]] = []
    pooled: dict[str, dict[str, list[int]]] = {"main": {}, "branch": {}}
    load_before = loadavg()

    def run_block(arm: str, rnd: int, repeat: bool) -> dict[str, Any]:
        root, database = arms[arm]
        load_start, waited = wait_quiet(args.load_max, args.load_wait)
        t0 = time.monotonic()
        raw = sh([sys.executable, str(Path(__file__).resolve()), "--worker", "--root", str(root),
                  "--database", database, "--what", args.what, "--callers", json.dumps(callers),
                  "--tool-args", json.dumps(tool_args), "--n", str(args.n), "--warmup", str(args.warmup),
                  "--series-reps", str(args.series_reps), "--tool-n", str(args.tool_n),
                  "--tool-warmup", str(args.tool_warmup)])
        block = {
            "arm": arm, "round": rnd, "repeat": repeat, "started_at": datetime.now(timezone.utc).isoformat(),
            "load_start": load_start, "waited_s": waited, "load_end": loadavg(),
            "seconds": round(time.monotonic() - t0, 1),
            "quiet_at_start": load_start[0] <= args.load_max,
        }
        block["_samples"] = json.loads(raw)["samples"]
        print(f"{arm} round {rnd}{' (repeat)' if repeat else ''}: {block['seconds']}s, "
              f"load {block['load_start']} -> {block['load_end']}", file=sys.stderr, flush=True)
        return block

    for rnd in range(1, args.rounds + 1):
        for arm in ("main", "branch"):
            block = run_block(arm, rnd, False)
            kept = [block]
            if block["load_end"][0] > args.load_repeat:
                kept.append(run_block(arm, rnd, True))
            for b in kept:
                for key, s in b.pop("_samples").items():
                    if isinstance(s, dict):
                        for step, v in s.items():
                            pooled[arm].setdefault(f"{key}/{step}", []).extend(v)
                    else:
                        pooled[arm].setdefault(key, []).extend(s)
                blocks.append(b)

    # The sql-language functions as first built, against the plpgsql ones shipped, under one
    # harness: both on the owner connection in a rolled-back transaction, as the service caller.
    before_sql = sh(["git", "-C", str(REPO_ROOT), "show", f"{args.before_commit}:db/caller.sql"])
    before_bodies = re.findall(r"^create or replace function .*?\n';$", before_sql, re.S | re.M)
    if len(before_bodies) != 2 or any("language sql" not in b for b in before_bodies):
        raise SystemExit(f"{args.before_commit}:db/caller.sql does not hold the two sql-language functions")
    harness: dict[str, list[float]] = {}
    for label, bodies in (("verification_before_sql", before_bodies), ("verification_shipped_same_harness", [])):
        load_start, waited = wait_quiet(args.load_max, args.load_wait)
        t0 = time.monotonic()
        token = sh([sys.executable, str(REPO_ROOT / "scripts" / "caller_token.py"), SERVICE])
        harness[label] = verification_per_call(owner, token, bodies, args.before_n, args.before_warmup,
                                               args.before_rows)
        blocks.append({"arm": label, "round": 1, "repeat": False,
                       "started_at": datetime.now(timezone.utc).isoformat(), "load_start": load_start,
                       "waited_s": waited, "load_end": loadavg(), "seconds": round(time.monotonic() - t0, 1),
                       "quiet_at_start": load_start[0] <= args.load_max})
        print(f"{label}: {blocks[-1]['seconds']}s, load {load_start} -> {blocks[-1]['load_end']}",
              file=sys.stderr, flush=True)

    counts = calls_per_query(REPO_ROOT, args.branch_database, callers, tool_args)

    results: dict[str, Any] = {}
    for arm, series in pooled.items():
        for key, s in sorted(series.items()):
            warm = args.tool_warmup if key.startswith("tools/") else (3 if "per_call" in key else args.warmup)
            results.setdefault(key, {})[arm] = stats(s, warm)
    for label, samples in harness.items():
        results[label] = {**stats(samples, args.before_warmup), "caller": SERVICE,
                          "shipped": label != "verification_before_sql"}
    for key, both in results.items():
        if both.get("main", {}).get("n") and both.get("branch", {}).get("n"):
            both["delta_median_us"] = round(both["branch"]["median_us"] - both["main"]["median_us"], 1)
            both["delta_p95_us"] = round(both["branch"]["p95_us"] - both["main"]["p95_us"], 1)

    try:
        model = sh(["sysctl", "-n", "hw.model"])
        cpu = sh(["sysctl", "-n", "machdep.cpu.brand_string"])
    except Exception:
        model, cpu = platform.machine(), platform.processor()
    evidence = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "machine": {"model": model, "cpu": cpu, "cores": os.cpu_count(), "os": platform.platform()},
        "postgres_version": version,
        "commits": {"main": args.main_commit, "branch": sh(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]),
                    "verification_before_sql": args.before_commit},
        "seed": SEED,
        "callers": {"partner": callers["partner"], "service": callers["service"]},
        "method": {
            "connection": "psycopg over TCP to localhost:5433 (Docker, OrbStack); statements never prepared; "
                          "one connection per step block, so connection set-up is outside every figure",
            "steps": f"begin, CALLER_SQL, `{STEP_QUERY}`, commit, each its own round trip",
            "verify_roundtrip": "the expression each tree's engagement_access policy compares against, read from "
                                "pg_policies (branch: current_person(); main: its person-id setting read), as "
                                "its own round trip in an open transaction with the caller set",
            "verify_per_call": f"server-side: (count over {SERIES} rows with the expression in the filter) minus "
                               f"(the same count without it), divided by {SERIES}",
            "verification_before_sql": (
                f"not shipped: the sql-language verify_caller() and current_person() from "
                f"{args.before_commit}, installed in a transaction on the owner connection that is "
                f"rolled back; current_person() per call over {args.before_rows} rows minus the bare "
                f"loop, as {SERVICE}. verification_shipped_same_harness is the shipped plpgsql pair "
                f"under the identical harness, so the two are directly comparable"),
            "backend": "every figure is from a warm backend: each block's connection runs its warm-up "
                       "first, so plpgsql's once-per-session compile and planning are outside them",
            "scoped_query": f"`{SCOPED_QUERY}` after the caller statement, query alone timed",
            "tools": "in-process Client(mcp) call_tool, each tree's own server, wall clock per call",
            "interleaving": f"{args.rounds} rounds of main then branch blocks, each a fresh subprocess with its own warm-up",
            "quiet_rule": f"block starts when 1-minute load <= {args.load_max} (waits up to {args.load_wait}s); "
                          f"a block ending above {args.load_repeat} is repeated once and both are kept",
            "calls_per_query": "pg_stat_user_functions deltas around one call of each tool, track_functions = all "
                               "for mcp_readonly in the branch database only during this step, then reset",
        },
        "tool_args": tool_args,
        "load": {"before": load_before, "blocks": blocks, "after": loadavg()},
        "results": results,
        "calls_per_query": counts,
        "aurora_formula": AURORA_FORMULA,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(evidence, indent=1, default=plain) + "\n")
    print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
