#!/usr/bin/env python3
"""Dump every read tool's output, for every principal and for no caller, on every fixture seed.

    python scripts/dump_tools.py --root <tree> --database bizdata --out /tmp/bizdata-r3-logs/dump-branch

Run once against main's tree (extracted with ``git archive``, seeded into a database of its
own) and once against this one, then compare the two directories byte for byte. It exists to
show that moving the caller check into the database changed who can forge a caller and nothing
about what a genuine caller reads: same rows, same figures, same refusals, for all 27
principals and for nobody.

Each tree reseeds with its own seed.py and reads through its own server, so the comparison is
of the two trees end to end rather than of two policy files. Both are driven the same way, with
auth off and the caller named by ``BIZDATA_DEV_PRINCIPAL``, which main resolves through
``principal_map`` and this tree resolves through a dev-signed token. ``--root`` is imported
first on ``sys.path``, which is why one process holds one tree and the two arms run separately.

Every principal gets every read tool, with every engagement id for the two that take one,
because a refusal is output too and a change in who is refused is exactly what this would have
to catch. The archive is pointed at an empty directory so ``get_run_ledger`` answers from the
data alone. ``--summary`` adds a SHA-256 per seed and per principal for the evidence file.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

FIXTURE_SEEDS = (42, 43, *range(9001, 9016))
PERIOD = "2026-08"
AS_OF = "2026-08-31"
PERIOD_START, PERIOD_END = "2026-08-01", "2026-08-31"
GROUPINGS = ("engagement", "person", "week", "role", "engagement,week")
NO_CALLER = "(none)"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", required=True, type=Path, help="the BizData tree to import and seed from")
    parser.add_argument("--database", required=True, help="database on localhost:5433 to seed and read")
    parser.add_argument("--out", required=True, type=Path, help="directory for seed-<n>.json")
    parser.add_argument("--seeds", default=",".join(map(str, FIXTURE_SEEDS)))
    parser.add_argument("--summary", type=Path, help="also write per-seed, per-principal SHA-256s here")
    return parser.parse_args(argv)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    owner = f"postgresql://bizdata:bizdata@localhost:5433/{args.database}"

    for name in ("BIZDATA_AUTH", "BIZDATA_DB_BACKEND", "BIZDATA_DEV_PRINCIPAL", "BIZDATA_ARCHIVE_BACKEND", "PGOPTIONS"):
        os.environ.pop(name, None)
    os.environ["BIZDATA_READ_DSN"] = f"postgresql://mcp_readonly:mcp_readonly@localhost:5433/{args.database}"
    os.environ["BIZDATA_ARCHIVE_DIR"] = tempfile.mkdtemp(prefix="bizdata-dump-archive-")
    sys.path.insert(0, str(root))

    import psycopg
    from mcp import Client

    from server import db, toollog
    from server.app import mcp

    toollog.logger.handlers.clear()
    toollog.logger.propagate = False

    async def run_as(principal: str, engagement_ids: list[int]) -> dict[str, Any]:
        os.environ["BIZDATA_DEV_PRINCIPAL"] = "" if principal == NO_CALLER else principal
        db._backend = None
        out: dict[str, Any] = {}
        async with Client(mcp) as client:

            async def call(key: str, tool: str, **arguments: Any) -> dict[str, Any] | None:
                result = await client.call_tool(tool, {"run_id": "dump", **arguments})
                if result.is_error:
                    out[key] = {"error": "; ".join(getattr(c, "text", "") for c in (result.content or []))}
                    return None
                out[key] = result.structured_content
                return result.structured_content

            await call("get_run_ledger", "get_run_ledger", period=PERIOD)
            cursor, page = None, 0
            while True:
                arguments: dict[str, Any] = {"as_of_date": AS_OF, "include_portfolio": True, "limit": 100}
                if cursor:
                    arguments["cursor"] = cursor
                body = await call(f"list_engagements/{page}", "list_engagements", **arguments)
                cursor, page = (body or {}).get("next_cursor"), page + 1
                if not cursor:
                    break
            for grouping in GROUPINGS:
                await call(f"get_time_summary/{grouping}", "get_time_summary",
                           period_start=PERIOD_START, period_end=PERIOD_END, group_by=grouping)
            for engagement_id in engagement_ids:
                await call(f"get_engagement_burn/{engagement_id}", "get_engagement_burn",
                           engagement_id=engagement_id, as_of_date=AS_OF)
                await call(f"get_financials/{engagement_id}", "get_financials",
                           engagement_id=engagement_id, period=PERIOD)
        return out

    args.out.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {}
    started = time.monotonic()
    for seed in (int(s) for s in args.seeds.split(",")):
        seed_started = time.monotonic()
        subprocess.run(
            [sys.executable, str(root / "scripts" / "seed.py"), "--seed", str(seed), "--period", PERIOD,
             "--dsn", owner, "--backend", "local"],
            check=True, capture_output=True,
        )
        with psycopg.connect(owner, autocommit=True) as conn:
            principals = [r[0] for r in conn.execute("select sub from principal_map order by sub")]
            engagement_ids = [r[0] for r in conn.execute("select id from engagements order by id")]
        dump = {p: asyncio.run(run_as(p, engagement_ids)) for p in [*principals, NO_CALLER]}
        (args.out / f"seed-{seed}.json").write_text(json.dumps(dump, indent=1, sort_keys=True, default=str) + "\n")
        summary[str(seed)] = {"all": digest(dump), "principals": {p: digest(v) for p, v in dump.items()}}
        print(f"seed {seed}: {len(principals)} principals and no caller, {len(engagement_ids)} engagements, "
              f"{time.monotonic() - seed_started:.1f}s", flush=True)
    if args.summary:
        args.summary.write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    print(f"total {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
