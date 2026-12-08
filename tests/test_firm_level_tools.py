"""AC-20: publish_pack and get_run_ledger are firm-level, and only a service principal is.

Both fingerprint or archive the whole period, so a partner scoped to their own engagements
would record a digest of their slice as the firm's. Each refusal must happen before any
work, which for publish_pack means before anything is written: the archive is a temporary
directory here and is asserted empty after every refusal.

publish_pack is exercised in its prepare phase only (finalize false), which mints upload
grants and writes nothing; what finalize does is scripts/check_publish.py's job.
"""

from __future__ import annotations

import pytest

from conftest import CEVAL, CEVAL_ID, CHECKS, CHECKS_ID, PERIOD, error_text, last_line, payload
from server import archive as archive_mod
from server import toollog

REFUSAL = "{tool} is a firm-level operation and this caller does not have firm-wide access"
ARTIFACT = f"engagement-book-{PERIOD}.xlsx"


def firm_level_calls(run_id: str) -> list[tuple[str, dict]]:
    return [
        ("get_run_ledger", {"period": PERIOD, "run_id": run_id}),
        ("publish_pack", {"run_id": run_id, "period": PERIOD, "artifacts": [ARTIFACT]}),
    ]


@pytest.fixture
def archive_dir(tmp_path, monkeypatch):
    """A fresh local archive, so the ledger starts empty and nothing touches the real one."""
    monkeypatch.setenv("BIZDATA_ARCHIVE_BACKEND", "local")
    monkeypatch.setenv("BIZDATA_ARCHIVE_DIR", str(tmp_path))
    monkeypatch.setattr(archive_mod, "_archive", None)
    return tmp_path


def _refused(tools, principal, expected_caller, archive_dir) -> None:
    toollog.forget()
    calls = firm_level_calls("test-ac20-refused")
    results = tools.run(principal, calls)
    for (name, _), result in zip(calls, results):
        assert result.is_error, f"{name} served {principal!r}"
        assert f"Error executing tool {name}: {REFUSAL.format(tool=name)}" in error_text(result)

        line = last_line(name)
        assert REFUSAL.format(tool=name) in (line.get("error") or ""), line
        assert (line["caller_person_id"], line["caller_kind"]) == expected_caller
    assert not any(archive_dir.rglob("*")), "a refused call wrote to the archive"


def test_partner_is_refused(seeded, tools, partners, archive_dir):
    """AC-20: a partner is refused by both tools with the firm-level error, and the
    refusal is logged with the partner as the caller."""
    p = partners[0]
    _refused(tools, p.sub, (p.person_id, "person"), archive_dir)


def test_unknown_subject_is_refused(seeded, tools, archive_dir):
    """AC-20: an unknown subject is refused and logged with no caller."""
    _refused(tools, "nobody", (None, None), archive_dir)


def test_no_caller_is_refused(seeded, tools, archive_dir):
    """AC-20: no caller is refused and logged with no caller."""
    _refused(tools, None, (None, None), archive_dir)


@pytest.mark.parametrize("principal, person_id", [(CHECKS, CHECKS_ID), (CEVAL, CEVAL_ID)])
def test_service_principals_are_served(seeded, tools, archive_dir, principal, person_id):
    """AC-20: bizdata-checks and ceval-reviewer get a ledger decision and upload grants,
    and the log records them as services."""
    toollog.forget()
    run_id = f"test-ac20-{principal}"
    ledger, prepared = tools.run(principal, firm_level_calls(run_id))

    ledger = payload(ledger)
    assert ledger["decision"] == "first_run", ledger
    prepared = payload(prepared)
    assert prepared["phase"] == "prepared"
    assert [u["filename"] for u in prepared["uploads"]] == [ARTIFACT]

    for name in ("get_run_ledger", "publish_pack"):
        line = last_line(name)
        assert "error" not in line
        assert (line["caller_person_id"], line["caller_kind"]) == (person_id, "service")
