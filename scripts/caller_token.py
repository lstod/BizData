#!/usr/bin/env python3
"""Print a dev-signed caller token for one principal, for a psql session as the owner.

    PGOPTIONS="-c app.caller_token=$(.venv/bin/python scripts/caller_token.py bizdata-checks)" \\
        psql "$BIZDATA_DSN" -f db/checks/health_v1.sql

The checks in db/checks/ read the views as the owner, and coverage and DSO come through
definer functions that return nothing without a caller, even for the owner. The caller used
to be a bare setting any session could write; it is now a token the database verifies
(db/caller.sql), so a check needs one too.

Mint one per psql call, never once per shell: a token lives sixty seconds and Postgres
refuses it after that, so a sweep that reused one would see its coverage weeks and DSO turn
empty partway through. Signed with the local dev key, which only a local seed installs, and
refused with auth on, so this mints nothing a deployed database would accept.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from server import signer  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print a dev-signed caller token (local only).")
    parser.add_argument("principal", help="a sub in principal_map, e.g. bizdata-checks or person-19")
    args = parser.parse_args(argv)
    try:
        print(signer.dev_token(args.principal))
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
