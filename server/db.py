"""Where the tools' queries run.

The read-side twin of scripts/writers.py, and the same seam for the same reason: steps 1
through 4 run against local Postgres in Docker, Aurora does not exist until step 5, and a
local-only query layer written now is a rewrite then. One interface, two backends, chosen
by ``BIZDATA_DB_BACKEND``.

Every query lives as text in db/sql/ with ``:name`` placeholders and is identical in both
backends. Only the binding differs: the RDS Data API takes ``:name`` natively, and psycopg
wants ``%(name)s``, so the local backend rewrites on the way in. Writing the files in the
Data API's form rather than psycopg's is deliberate — the form that survives to production
is the one that should be in the repository, and it reads as SQL rather than as Python
string formatting.

The rewrite is a scanner rather than a regular expression, and that is not fastidiousness.
A ``:name`` pattern applied to this repository's SQL eats the second half of every
``::date`` cast, and there are colons inside the comments and string literals too. The
scanner below skips casts, line comments, block comments, quoted literals and quoted
identifiers, which is the whole grammar these files use.

**Scoping.** Every query runs in a transaction of its own that first sets
``app.caller_token`` with ``set_config(..., true)`` and only then runs the tool's SQL. The
row-level security policies in db/rls.sql call ``current_person()``, which verifies that
token's signature and expiry inside Postgres (db/caller.sql) and sees nothing when it is
empty or does not verify. The server says who the caller is only in a form the database can
check: a session holding the read role's password can set any setting, but cannot sign a
token. Transaction-local because the Data API gives each call its own session, so a
session-level setting would not reach the next call, and because a setting that outlived its
transaction is the next caller's scope. The subject is resolved to a person inside the same
statement, through ``principal_map``, so an unknown subject fails closed in SQL rather than
in a Python lookup that could go stale across a reseed.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Protocol, Sequence

from server import caller

REPO_ROOT = Path(__file__).resolve().parents[1]
SQL_DIR = REPO_ROOT / "db" / "sql"

# The owner, for seeding and reseeding: DDL, loads, roles, policies. Never the read path.
# Superusers and table owners without FORCE skip row-level security, so a server reading
# through this would see the whole firm whatever caller it bound.
DEFAULT_DSN = "postgresql://bizdata:bizdata@localhost:5433/bizdata"

# What the tools read through. Its own variable rather than BIZDATA_DSN, because Ceval and
# most shells export BIZDATA_DSN as the owner for reseeding, and inheriting that here would
# put the server back on the superuser without anything saying so.
READ_DSN = "postgresql://mcp_readonly:mcp_readonly@localhost:5433/bizdata"

# Step 1 of every query. Sets the token and returns the person id it verifies to as text
# ('' when there is no token or it does not verify) and that person's kind. The setting is
# established even with no token, as the empty string, so no query ever runs on whatever a
# pooled or reused session happened to hold.
#
# verify_caller() is handed the value set_config returned rather than reading the setting
# itself. Expressions in one target list have no guaranteed order, so a sibling that read
# the setting could see it before it was set; an argument cannot be evaluated before the
# value it is computed from.
#
# It also says whether the session's role skips row-level security. That rides along here
# rather than in a check of its own because on the Data API a check of its own is a fifth
# HTTPS call per query, and there is no connection to check once and remember.
CALLER_SQL = (
    "select coalesce(v.person_id::text, '') as person_id, v.kind, "
    "(select rolsuper or rolbypassrls from pg_roles where rolname = current_user) as privileged "
    "from (select set_config('app.caller_token', :caller_token::text, true) as token) s "
    "left join lateral verify_caller(s.token) v on true"
)

PRIVILEGED_REFUSAL = (
    "Refusing to query as a superuser or BYPASSRLS role: row-level security would not apply. "
    "Point BIZDATA_READ_DSN (or, on aws, BIZDATA_SECRET_ARN) at mcp_readonly; the owner is for seeding."
)

# Postgres identifier rules, near enough: a placeholder is a colon followed by a letter or
# underscore. Anything else after a colon is an operator or punctuation and is left alone.
_NAME_START = re.compile(r"[A-Za-z_]")
_NAME_CHAR = re.compile(r"[A-Za-z0-9_]")


class QueryError(RuntimeError):
    """A query could not be prepared, or must not run on the connection it was given.

    Always a bug in the repository or its configuration, never in the input.
    """


def _scan(sql: str):
    """Walk ``sql``, yielding ``(kind, text)`` where kind is 'sql', 'skip' or a param name.

    'skip' is anything the rewriter must pass through untouched: comments, string
    literals, quoted identifiers, and ``::`` casts.
    """
    i, n = 0, len(sql)
    start = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            end = n if end == -1 else end
        elif ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
        elif ch in "'\"":
            # Doubled quotes escape themselves in both literals and identifiers.
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            end = j
        elif ch == ":" and nxt == ":":
            end = i + 2
        elif ch == ":" and _NAME_START.match(nxt or ""):
            j = i + 1
            while j < n and _NAME_CHAR.match(sql[j]):
                j += 1
            if start < i:
                yield "sql", sql[start:i]
            yield "param", sql[i + 1 : j]
            i = start = j
            continue
        else:
            i += 1
            continue

        if start < i:
            yield "sql", sql[start:i]
        yield "skip", sql[i:end]
        i = start = end

    if start < n:
        yield "sql", sql[start:n]


def placeholders(sql: str) -> set[str]:
    """Every ``:name`` in ``sql``, ignoring casts, comments and quoted text."""
    return {text for kind, text in _scan(sql) if kind == "param"}


def to_pyformat(sql: str) -> str:
    """Rewrite ``:name`` to psycopg's ``%(name)s``.

    Every other percent sign in the text is doubled, including the ones inside string
    literals and comments. psycopg scans the whole query for ``%`` and does not care that
    a given one sits inside quotes, so ``format('%s%%', x)`` in a query that also carries
    a named parameter is read as a positional placeholder and the call fails with the two
    styles mixed. Doubling here and letting psycopg halve it back is the only correct
    order.
    """
    parts: list[str] = []
    for kind, text in _scan(sql):
        parts.append(f"%({text})s" if kind == "param" else text.replace("%", "%%"))
    return "".join(parts)


def split_statements(sql: str) -> list[str]:
    """Split a file into statements on semicolons the scanner agrees are separators.

    The Data API takes one statement per call where psycopg takes a whole file, so
    ``db/schema.sql`` and the view files have to be broken up on the way to Aurora. The
    same scanner that protects ``::`` casts from the rewriter protects semicolons inside
    comments and string literals from this, which is the entire reason it was written as a
    scanner at step 3 rather than a regular expression.

    Nothing in db/ uses a dollar-quoted body, so there is no function-boundary case to
    handle. If one ever appears this will split it in half, loudly, on the first run.
    """
    statements: list[str] = []
    current: list[str] = []
    for kind, text in _scan(sql):
        if kind != "sql":
            current.append(f":{text}" if kind == "param" else text)
            continue
        while ";" in text:
            head, _, text = text.partition(";")
            current.append(head)
            if statement := "".join(current).strip():
                statements.append(statement)
            current = []
        current.append(text)
    if statement := "".join(current).strip():
        statements.append(statement)
    return statements


@lru_cache(maxsize=None)
def load_sql(name: str) -> str:
    """Read ``db/sql/<name>.sql``. Cached: these are read-only files read on every call."""
    path = SQL_DIR / f"{name}.sql"
    try:
        return path.read_text()
    except FileNotFoundError:
        raise QueryError(f"No query file at {path.relative_to(REPO_ROOT)}") from None


def check_params(sql: str, params: dict[str, Any], where: str) -> None:
    """Fail loudly on a placeholder with no value, or a value with no placeholder.

    psycopg raises on the first and silently ignores the second, and an ignored parameter
    is a filter that quietly did not apply — a tool that returns the whole portfolio when
    it was asked for one client.
    """
    wanted = placeholders(sql)
    given = set(params)
    if missing := wanted - given:
        raise QueryError(f"{where}: no value for {', '.join(sorted(missing))}")
    if extra := given - wanted:
        raise QueryError(f"{where}: {', '.join(sorted(extra))} bound but never used")


class Backend(Protocol):
    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]: ...

    def resolve(self) -> tuple[int | None, str | None]: ...


def _caller_params() -> dict[str, str]:
    """CALLER_SQL's one parameter: this call's token, or '' for no caller."""
    return {"caller_token": caller.current_token() or ""}


def _resolved(row: dict[str, Any] | None) -> tuple[int | None, str | None]:
    """Step 1's row as (person_id, kind), recorded for the logs before anything else runs.

    Recorded here rather than after the query so that a tool whose SQL fails still logs
    who it failed for. A privileged session is refused here, before the tool's SQL is sent;
    raising inside the transaction is what rolls it back on both backends.
    """
    if (row or {}).get("privileged"):
        raise QueryError(PRIVILEGED_REFUSAL)
    text = (row or {}).get("person_id")
    person_id = int(text) if text not in (None, "") else None
    kind = (row or {}).get("kind") if person_id is not None else None
    caller.record(person_id, kind)
    return person_id, kind


# DSNs whose role has already been checked for superuser and BYPASSRLS. Per process, and
# only ever a pass: a refused DSN is refused on every call rather than cached as a verdict.
_checked_dsns: set[str] = set()


class LocalBackend:
    """psycopg against local Postgres, one connection per query.

    Per query rather than pooled, and that is the point rather than a shortcut: the Data
    API at step 5 is a stateless HTTPS call with no connection to hold, and the Lambda it
    runs in has nowhere sensible to keep a pool. Matching that shape now means nothing
    about connection lifetime changes when the backend swaps.

    Every query runs in a read-only transaction, and connects as ``mcp_readonly`` through
    ``BIZDATA_READ_DSN``. The read-only flag is belt to the role's braces: the role is what
    makes row-level security apply at all, so the first connection to each DSN is checked
    and refused if it is a superuser or BYPASSRLS, either of which would read the whole
    firm with every policy in place.
    """

    def __init__(self, dsn: str | None = None) -> None:
        import psycopg  # imported here so the aws path never needs it installed

        self._psycopg = psycopg
        self.dsn = dsn or os.environ.get("BIZDATA_READ_DSN", READ_DSN)

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = params or {}
        check_params(sql, params, "query")

        # A query with no placeholders is handed to psycopg with no parameters at all,
        # rather than an empty dict. Otherwise psycopg treats the text as a format string
        # and every literal percent sign in it would need doubling for no reason.
        text, values = (to_pyformat(sql), params) if params else (sql, None)

        with self._transaction() as cur:
            cur.execute(to_pyformat(CALLER_SQL), _caller_params())
            _resolved(cur.fetchone())
            cur.execute(text, values)
            return list(cur.fetchall())

    def resolve(self) -> tuple[int | None, str | None]:
        """Resolve the current caller in a transaction with nothing else in it."""
        with self._transaction() as cur:
            cur.execute(to_pyformat(CALLER_SQL), _caller_params())
            return _resolved(cur.fetchone())

    def _refuse_privileged(self, conn: Any) -> None:
        if self.dsn in _checked_dsns:
            return
        row = conn.execute(
            "select rolsuper or rolbypassrls as bypasses from pg_roles where rolname = current_user"
        ).fetchone()
        if row is None or row["bypasses"]:
            raise QueryError(PRIVILEGED_REFUSAL)
        _checked_dsns.add(self.dsn)

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        from psycopg.rows import dict_row

        # Autocommit so that conn.transaction() is the real BEGIN READ ONLY ... COMMIT rather
        # than a savepoint inside the implicit transaction the privilege check would open.
        with self._psycopg.connect(self.dsn, row_factory=dict_row, autocommit=True) as conn:
            self._refuse_privileged(conn)
            conn.read_only = True
            with conn.transaction(), conn.cursor() as cur:
                # UTC explicitly, because half the mess in this dataset is about when a
                # row was filed and db/checks/ compares against UTC instants.
                cur.execute("set time zone 'UTC'")

                # JIT off, and this one is worth more than it looks. The tool queries read
                # a stack of four views, and the planner's estimate for that stack comes
                # out around 1.5 million — far above the default jit_above_cost of 100000
                # — so Postgres compiles the plan before running it. Measured on
                # list_engagements: 2.6 seconds with JIT, 0.22 without, and the compile
                # time shows up in no plan node, so EXPLAIN ANALYZE reports a query that
                # accounts for a tenth of its own runtime.
                #
                # The estimate is wrong rather than the query being expensive. JIT pays for
                # itself on long analytical scans; every query here is tens of milliseconds
                # of actual work, so it can only ever be overhead.
                #
                # Step 5 needs this as an Aurora cluster parameter rather than a statement:
                # the Data API gives each call its own session, so a SET does not survive
                # to the query that follows it.
                cur.execute("set jit = off")

                yield cur


class AwsBackend:
    """RDS Data API against Aurora Serverless v2, over HTTPS with no connection at all.

    The port turned out to be nearly nothing, which is the whole return on the seam: the
    files in db/sql/ are already in the Data API's ``:name`` form and already carry their
    own casts, so the text goes down unchanged and the binding is one branch on ``None``.
    What real work there is happens on the way back, in ``server/dataapi.py``, turning
    positional typed fields into the dict rows psycopg would have produced.

    No pooling and no connection lifetime, matching ``LocalBackend``'s deliberate
    one-connection-per-query shape. Read-only here is a Postgres grant rather than a
    transaction flag: the Lambda holds the ``mcp_readonly`` secret and nothing else.

    Two settings this backend does not send and cannot. ``set jit = off`` and ``set time
    zone 'UTC'`` are per-session and the Data API gives every call its own session, so
    they are attached to the ``mcp_readonly`` role instead — see db/seeds/mcp_readonly.sql
    for why that is the role rather than a cluster parameter, and for the finding that
    Aurora ships JIT off already where community Postgres 16 ships it on.

    Scoping is the one thing that cannot be attached to the role, and it is why a query is
    four HTTPS calls here rather than one: begin, set the caller, run the query, commit. The
    Data     API shares a session only inside a transaction, so ``set_config(..., true)`` in its
    own call would be gone before the query arrived. The same statement reports whether the
    secret's role skips row-level security, so a master secret handed to the server is
    refused before the query is sent rather than serving the firm.
    """

    def __init__(self, dsn: str | None = None) -> None:
        from server.dataapi import DataApi

        self.api = DataApi.from_env()

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = params or {}
        check_params(sql, params, "query")
        with self._transaction() as transaction_id:
            _resolved(self._caller_row(transaction_id))
            return self.api.execute_in(transaction_id, sql, params)

    def resolve(self) -> tuple[int | None, str | None]:
        """Resolve the current caller in a transaction with nothing else in it."""
        with self._transaction() as transaction_id:
            return _resolved(self._caller_row(transaction_id))

    def _caller_row(self, transaction_id: str) -> dict[str, Any] | None:
        rows = self.api.execute_in(transaction_id, CALLER_SQL, _caller_params())
        return rows[0] if rows else None

    @contextmanager
    def _transaction(self) -> Iterator[str]:
        transaction_id = self.api.begin()
        try:
            yield transaction_id
            self.api.commit(transaction_id)
        except BaseException:
            try:
                self.api.rollback(transaction_id)
            except Exception:
                # The original error is the one worth raising. A transaction left open by a
                # failed rollback holds no locks a read takes and the Data API expires it.
                pass
            raise


BACKENDS = {"local": LocalBackend, "aws": AwsBackend}


def get_backend(backend: str | None = None, dsn: str | None = None) -> Backend:
    name = (backend or os.environ.get("BIZDATA_DB_BACKEND") or "local").lower()
    try:
        cls = BACKENDS[name]
    except KeyError:
        raise SystemExit(
            f"Unknown BIZDATA_DB_BACKEND {name!r}. Expected one of: {', '.join(sorted(BACKENDS))}."
        ) from None
    return cls(dsn)


_backend: Backend | None = None


def backend() -> Backend:
    """The process-wide backend, built on first use.

    Lazy rather than built at import so that importing server.app — which the tests and
    the Lambda both do — does not require a reachable database.
    """
    global _backend
    if _backend is None:
        _backend = get_backend()
    return _backend


def query(name: str, params: dict[str, Any] | None = None, **substitutions: str) -> list[dict[str, Any]]:
    """Run ``db/sql/<name>.sql``.

    ``substitutions`` fills ``{marker}`` slots in the file, which exist only where a
    grouping expression varies and a bound parameter cannot reach — see
    db/sql/get_time_summary.sql. Values come from fixed dictionaries in the tool modules,
    never from tool arguments.
    """
    sql = load_sql(name)
    if substitutions:
        sql = sql.format(**substitutions)
    return backend().query(sql, params)


def resolve_caller() -> tuple[int | None, str | None]:
    """(person_id, kind) for the current caller, (None, None) for none or an unknown one."""
    return backend().resolve()


def all_query_names() -> Sequence[str]:
    """Every query file, for the harness that checks they all parse and bind."""
    return sorted(p.stem for p in SQL_DIR.glob("*.sql"))
