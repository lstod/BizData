#!/usr/bin/env python3
"""Seed a BizData database.

    python scripts/seed.py --seed 42 --period 2026-08

Deterministic: the same seed and period produce byte-identical tables, which is what
db/checks/checksums.sql exists to prove. A different seed produces a different but
equally reproducible consultancy, which is what makes the reserved fixture seeds in the
README usable as a comparable scorecard for project #2.

The schema is dropped and recreated by default. Every row in this database is synthetic
and regenerating it costs seconds, so a reset is the sane default; pass --no-schema to
load on top of an existing schema instead.

After the rows land, the scoring model in db/seeds/ and the health views in db/views/ are
applied on every run. They are seed-independent reference objects, but the schema reset
drops the views along with the tables they read, so reapplying is not optional.

Per-caller scoping rides the same run, in this order: the three roles, the access tables
(db/access.sql) and their rows, the caller's verification (db/caller.sql) and, locally,
the dev key, the row-level security policies (db/rls.sql), the read role's grants, then
the scoring model, the definer functions (db/definer.sql) and the views. Policies and
grants belong to tables, and the tables are recreated on every full seed, so none of it is
a one-off. The one exception is the key table in caller_auth, which persists: a reseed
must never be the thing that loses a production key.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The repository root too, for server.signer: the dev key is defined there and only there.
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))

from generator import ACCESS_ATTRS, ACCESS_COLUMNS, COLUMNS, generate  # noqa: E402
from writers import TABLE_ORDER, Writer, get_writer  # noqa: E402

from server import signer  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "db" / "schema.sql"
ACCESS_PATH = REPO_ROOT / "db" / "access.sql"
CALLER_PATH = REPO_ROOT / "db" / "caller.sql"
RLS_PATH = REPO_ROOT / "db" / "rls.sql"
GRANTS_PATH = REPO_ROOT / "db" / "seeds" / "mcp_readonly.sql"

# The local read role's password. Synthetic data on a laptop port, and the same string is
# the default read DSN in server/db.py; on Aurora the role and its password are
# scripts/bootstrap_aurora.py's, from Secrets Manager.
LOCAL_READ_PASSWORD = "mcp_readonly"

# Applied after the generated rows are in, in this order. The scoring model has to exist
# before the views that read it, the definer functions before the two views that call
# them, each view before the one that reads it, and all of them have to be reapplied on
# every run because db/schema.sql drops the six tables with CASCADE, which takes the views
# with them.
#
# These are not generated data and do not depend on --seed. They are here rather than in
# the README as five more psql lines because a database seeded without them is a database
# where every step-3 tool fails on a missing relation.
POST_LOAD_PATHS = (
    REPO_ROOT / "db" / "seeds" / "scoring_weights.sql",
    REPO_ROOT / "db" / "definer.sql",
    REPO_ROOT / "db" / "views" / "portfolio_coverage_v1.sql",
    REPO_ROOT / "db" / "views" / "engagement_burn_v1.sql",
    REPO_ROOT / "db" / "views" / "engagement_financials_v1.sql",
    REPO_ROOT / "db" / "views" / "engagement_health_v1.sql",
    REPO_ROOT / "db" / "views" / "portfolio_summary_v1.sql",
)

PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate and load a synthetic professional services portfolio.",
    )
    parser.add_argument("--seed", type=int, required=True, help="integer seed; determines the portfolio")
    parser.add_argument("--period", required=True, help="demo period as YYYY-MM, e.g. 2026-08")
    parser.add_argument("--dsn", help="Postgres DSN; defaults to BIZDATA_DSN or the compose database")
    parser.add_argument(
        "--backend",
        choices=("local", "aws"),
        help="overrides BIZDATA_DB_BACKEND. aws lands at step 5",
    )
    parser.add_argument(
        "--no-schema",
        action="store_true",
        help="skip applying db/schema.sql, which otherwise drops and recreates every table",
    )
    parser.add_argument(
        "--views-only",
        action="store_true",
        help="apply db/views/ and the scoring weights, load no rows; for adding a view to a "
             "database that already holds the right data",
    )
    parser.add_argument(
        "--mess-report",
        type=Path,
        help="write the mess case anchors to this path as JSON",
    )
    args = parser.parse_args(argv)
    if not PERIOD_RE.match(args.period):
        parser.error(f"--period must look like YYYY-MM, got {args.period!r}")
    return args


def existing_roles(writer: Writer) -> set[str]:
    rows = writer.query(
        "select rolname from pg_roles "
        "where rolname in ('mcp_readonly', 'scope_definer', 'caller_verifier')"
    )
    return {r["rolname"] for r in rows}


def ensure_roles(writer: Writer) -> list[str]:
    """Create the read role (locally) and the two definer roles (everywhere) if absent.

    Existence is checked here rather than in a DO block, for the same reason
    bootstrap_aurora.py does it: the splitter that feeds files to the Data API does not
    parse dollar-quoted bodies. Roles are cluster-wide and outlive every reseed, so a
    role that exists is left as it is.

    No role here is superuser or BYPASSRLS, and that is the property everything rests
    on: either attribute skips row-level security even under FORCE. caller_verifier is
    the only one that can read a caller key, and it owns nothing but the two functions in
    db/caller.sql.
    """
    present = existing_roles(writer)
    created = []

    if "mcp_readonly" not in present:
        if writer.name != "local":
            # On Aurora the role's password lives in Secrets Manager and only
            # bootstrap_aurora.py handles it. Stopping here, before anything is dropped,
            # beats a seed that dies at the first policy naming a role that is not there.
            raise SystemExit(
                "mcp_readonly does not exist on this cluster. Run "
                "scripts/bootstrap_aurora.py first, then seed again."
            )
        writer.apply_sql(
            f"create role mcp_readonly with login password '{LOCAL_READ_PASSWORD}' "
            f"nosuperuser nobypassrls"
        )
        created.append("mcp_readonly")

    for role in ("scope_definer", "caller_verifier"):
        if role not in present:
            writer.apply_sql(f"create role {role} with nologin nosuperuser nobypassrls")
            created.append(role)

    if writer.name == "aws":
        # The Aurora master is not a superuser. In PostgreSQL 16 giving a function to
        # another owner needs membership in that role and the new owner's CREATE on the
        # schema, so the `alter function ... owner to` in db/definer.sql and db/caller.sql
        # fails without both.
        for role in ("scope_definer", "caller_verifier"):
            writer.apply_sql(f"grant {role} to current_user")
            writer.apply_sql(f"grant create on schema public to {role}")

    return created


def require_pgcrypto_placement(writer: Writer) -> None:
    """Stop if pgcrypto is installed anywhere but caller_auth.

    `create extension if not exists ... with schema caller_auth` does nothing when the
    extension already exists elsewhere, and pgcrypto in public would leave hmac() callable
    by the read role. Moving it is a decision about whatever else uses it there, so it is
    left to whoever runs this, before anything is dropped.
    """
    rows = writer.query(
        "select extnamespace::regnamespace::text as schema from pg_extension "
        "where extname = 'pgcrypto'"
    )
    if rows and rows[0]["schema"] != "caller_auth":
        raise SystemExit(
            f"pgcrypto is installed in schema {rows[0]['schema']}, and db/caller.sql needs it "
            f"in caller_auth so that mcp_readonly cannot call it. Move it with `alter "
            f"extension pgcrypto set schema caller_auth` (after `create schema if not exists "
            f"caller_auth`), or drop it, then seed again."
        )


def dev_key_sql(writer: Writer) -> str | None:
    """The upsert that makes server/signer.py's dev key live, or None off the local backend.

    An upsert rather than an insert, so a key some test expired, or pushed into the future,
    by hand is live again after the next seed; never a delete, because no seed removes a key. The aws backend
    gets None: a token signed with a key in a public repository must verify against
    nothing deployed.
    """
    if writer.name != "local":
        return None
    return (
        f"insert into caller_auth.caller_keys (kid, secret) "
        f"values ('{signer.DEV_KID}', '\\x{signer.DEV_KEY.hex()}'::bytea) "
        f"on conflict (kid) do update set secret = excluded.secret, "
        f"not_before = least(caller_auth.caller_keys.not_before, excluded.not_before), not_after = null"
    )


def grants_sql(writer: Writer) -> str:
    """db/seeds/mcp_readonly.sql, filled in for whichever database and owner this is."""
    row = writer.query("select current_database() as database, current_user as owner")[0]
    return GRANTS_PATH.read_text().format(database=row["database"], owner=row["owner"])


def require_full_seed(writer: Writer) -> None:
    """--views-only re-applies the definer functions, which name both roles, read
    engagement_access and call current_person(). On a database no full seed of this
    version has touched, say so rather than fail on the first missing name."""
    missing = sorted({"mcp_readonly", "scope_definer", "caller_verifier"} - existing_roles(writer))
    if not writer.query("select to_regclass('public.engagement_access') is not null as ok")[0]["ok"]:
        missing.append("engagement_access")
    if not writer.query("select to_regprocedure('public.current_person()') is not null as ok")[0]["ok"]:
        missing.append("current_person()")
    if missing:
        raise SystemExit(
            f"--views-only needs a database a full seed has prepared; missing "
            f"{', '.join(missing)}. Run seed.py without --views-only first."
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    started = time.monotonic()
    portfolio = generate(args.seed, args.period)
    generated = time.monotonic()

    try:
        writer = get_writer(args.backend, args.dsn)
    except NotImplementedError as exc:
        # The aws backend is a deliberate stub until step 5. A traceback would suggest
        # something broke rather than that something has not been built yet.
        raise SystemExit(str(exc)) from None

    try:
        # --views-only exists for one situation, and step 7 is it: a new view has to reach a
        # database that already holds the right rows. Against Aurora the alternative is
        # pushing forty thousand time entries back over the Data API to change nothing, which
        # is slow enough that it gets skipped, and a view that gets skipped is the deployment
        # gap step 6 already paid for once. `create or replace view` makes this idempotent.
        #
        # It leaves the access tables, the roles and the policies alone: none of them is a
        # view, and re-running them is a full seed's job.
        applied: list[Path] = []
        created: list[str] = []
        if args.views_only:
            require_full_seed(writer)
        else:
            # Roles are cluster-wide and depend on no table, so they are settled before
            # anything is dropped. On Aurora that is also where a missing mcp_readonly
            # stops the run, while the data is still intact.
            created = ensure_roles(writer)
            require_pgcrypto_placement(writer)

            if not args.no_schema:
                writer.apply_sql(SCHEMA_PATH.read_text())

            counts = {}
            for table in TABLE_ORDER:
                rows = getattr(portfolio, table)
                counts[table] = writer.load(table, COLUMNS[table], rows)

            # The access tables are created only now, after the rows they reference, and
            # outside TABLE_ORDER, which stays the six generated tables.
            writer.apply_sql(ACCESS_PATH.read_text())
            for table, columns in ACCESS_COLUMNS.items():
                rows = getattr(portfolio, ACCESS_ATTRS[table])
                counts[table] = writer.load(table, columns, rows)

            # After principal_map is recreated, which takes caller_verifier's grant on it,
            # and before the policies that call current_person().
            writer.apply_sql(CALLER_PATH.read_text())
            if (dev_key := dev_key_sql(writer)) is not None:
                writer.apply_sql(dev_key)

            writer.apply_sql(RLS_PATH.read_text())
            # Every seed, not just the first: `grant select on all tables` covers the
            # tables that exist when it runs, and these were all just recreated.
            writer.apply_sql(grants_sql(writer))
            applied += [ACCESS_PATH, CALLER_PATH, RLS_PATH, GRANTS_PATH]

        for path in POST_LOAD_PATHS:
            writer.apply_sql(path.read_text())
        applied += POST_LOAD_PATHS
    finally:
        writer.close()

    loaded = time.monotonic()

    print(f"seed {args.seed}, period {args.period}")
    if args.views_only:
        print("views only, no rows loaded")
    else:
        print(f"window {portfolio.window_start} to {portfolio.window_end}")
        for table in (*TABLE_ORDER, *ACCESS_COLUMNS):
            print(f"  {table:<17} {counts[table]:>7,}")
    for role in created:
        print(f"  created role      {role}")
    for path in applied:
        print(f"  applied           {path.relative_to(REPO_ROOT)}")
    print(f"generated in {generated - started:.1f}s, loaded in {loaded - generated:.1f}s")

    if args.mess_report:
        args.mess_report.write_text(json.dumps(portfolio.mess, indent=2, default=str) + "\n")
        print(f"mess case anchors written to {args.mess_report}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
