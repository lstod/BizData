"""AC-18: the dev key reaches a local database only, and is written down once.

The dev key is in a public repository, so a token signed with it must verify against nothing
deployed. seed.py upserts it on the local backend and must never send it on the aws backend.
That is checked on the writer's calls rather than on a database: scripts/seed.py's main() is
driven with a fake writer standing in for the Data API one, which answers the few catalog
questions seed.py asks and records every statement, query and load. The same fake named
``local`` is the control, so a search that never matched anything cannot pass for absence.

Needs no database. The second half is a search of the repository for the key itself: one
definition, in server/signer.py, and every other user imports it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

import pytest

import seed
from conftest import PERIOD, REPO_ROOT, SEED
from server import signer

KEY_FORMS = (signer.DEV_KEY.decode("ascii"), signer.DEV_KEY.hex())


class FakeWriter:
    """Records every call seed.py makes. Answers as a database a full seed has prepared,
    with pgcrypto where db/caller.sql puts it."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.applied: list[str] = []
        self.queries: list[str] = []
        self.loaded: list[tuple[str, list[tuple]]] = []

    def apply_sql(self, sql: str) -> None:
        self.applied.append(sql)

    def query(self, sql: str) -> list[dict]:
        self.queries.append(sql)
        if "from pg_roles" in sql:
            return [{"rolname": r} for r in ("mcp_readonly", "scope_definer", "caller_verifier")]
        if "from pg_extension" in sql:
            return [{"schema": "caller_auth"}]
        if "current_database()" in sql:
            return [{"database": "bizdata", "owner": "bizdata_master"}]
        if "to_regclass" in sql or "to_regprocedure" in sql:
            return [{"ok": True}]
        raise AssertionError(f"seed.py asked something the fake does not know: {sql}")

    def load(self, table: str, columns: Sequence[str], rows: Iterable[tuple]) -> int:
        rows = list(rows)
        self.loaded.append((table, rows))
        return len(rows)

    def close(self) -> None:
        pass

    def everything(self) -> str:
        """Every statement, query, table name and row value the writer was handed."""
        values = [repr(row) for _, rows in self.loaded for row in rows]
        return "\n".join([*self.applied, *self.queries, *(t for t, _ in self.loaded), *values])


def run_seed(monkeypatch, backend: str, *extra: str) -> FakeWriter:
    writer = FakeWriter(backend)
    monkeypatch.setattr(seed, "get_writer", lambda name, dsn: writer)
    assert seed.main(["--seed", str(SEED), "--period", PERIOD, "--backend", backend, *extra]) == 0
    return writer


def key_writes(writer: FakeWriter) -> list[str]:
    text = writer.everything()
    found = [form for form in KEY_FORMS if form in text]
    found += [s for s in writer.applied if "caller_keys" in s and "insert" in s.lower()]
    return found


def test_aws_seed_never_writes_the_dev_key(monkeypatch, capsys):
    """AC-18: a full aws seed applies db/caller.sql but sends no statement, query or row
    carrying the dev key, in any form, and inserts into caller_keys nowhere."""
    writer = run_seed(monkeypatch, "aws")
    assert any("create or replace function public.verify_caller" in s for s in writer.applied)
    assert key_writes(writer) == []


def test_aws_views_only_never_writes_the_dev_key(monkeypatch, capsys):
    """AC-18: the same for --views-only, the other path seed.py takes against Aurora."""
    writer = run_seed(monkeypatch, "aws", "--views-only")
    assert writer.applied
    assert key_writes(writer) == []


def test_local_seed_writes_it_once(monkeypatch, capsys):
    """The control: the same run named local upserts the dev key exactly once, after
    db/caller.sql and before db/rls.sql, so the search above would have found it."""
    writer = run_seed(monkeypatch, "local")
    upserts = [i for i, s in enumerate(writer.applied) if signer.DEV_KEY.hex() in s]
    assert len(upserts) == 1
    [at] = upserts
    caller_sql = next(i for i, s in enumerate(writer.applied) if "public.verify_caller" in s)
    rls = next(i for i, s in enumerate(writer.applied) if "scope_by_caller" in s)
    assert caller_sql < at < rls
    assert f"'{signer.DEV_KID}'" in writer.applied[at] and "on conflict (kid) do update" in writer.applied[at]
    assert "not_before = least(" in writer.applied[at] and "not_after = null" in writer.applied[at]


def _repository_files() -> Iterable[Path]:
    skip = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
    for path in REPO_ROOT.rglob("*"):
        if path.is_file() and not skip & set(path.relative_to(REPO_ROOT).parts):
            yield path


@pytest.mark.parametrize("form", KEY_FORMS, ids=("text", "hex"))
def test_the_dev_key_is_defined_once(form):
    """AC-18: the dev key's value appears in exactly one file in the repository,
    server/signer.py, once; everything else (seed.py, caller.py, scripts/caller_token.py,
    these tests) imports it."""
    hits = {}
    for path in _repository_files():
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        if form in text:
            hits[path.relative_to(REPO_ROOT).as_posix()] = text.count(form)
    expected = {"server/signer.py": 1} if form == KEY_FORMS[0] else {}
    assert hits == expected
