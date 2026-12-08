#!/usr/bin/env bash
# Prove per-caller scoping left the generated data alone, on every fixture seed.
#
#   scripts/check_checksums_vs_main.sh
#
# For each seed: load it with main's seed.py and take the six table checksums; load it
# with this branch's seed.py, twice, and take the checksums each time. It passes when the
# six original tables match main byte for byte (DocMess imports the generator, and
# db/checks/checksums.sql is the determinism record), the two runs on this branch are
# identical including principal_map and engagement_access, and the access rows have the
# shape the staffing says they should: one lead per staffed engagement, one staff row per
# other staffed person, a service row per engagement for each service principal, and one
# principal per person plus the services.
#
# main is extracted with `git archive`, never `git worktree add`: main is checked out in
# another directory, and even a detached worktree writes into the shared .git. Whatever
# happens, the database is left holding seed 42 from this branch, which is what everything
# else on the machine expects to find.

set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
DSN=${BIZDATA_DSN:-postgresql://bizdata:bizdata@localhost:5433/bizdata}
PY=${PYTHON:-$REPO/.venv/bin/python}
MAIN_REF=${MAIN_REF:-db98e8e}
MAIN_DIR=${BIZDATA_MAIN_DIR:-/tmp/bizdata-main}
# Removed and re-extracted on every run, so it must be a scratch path.
case "$MAIN_DIR" in /tmp/bizdata-*) ;; *) echo "BIZDATA_MAIN_DIR must be under /tmp/bizdata-*, got $MAIN_DIR" >&2; exit 2 ;; esac
PERIOD=2026-08
SEEDS=${SEEDS:-"42 43 9001 9002 9003 9004 9005 9006 9007 9008 9009 9010 9011 9012 9013 9014 9015"}
WORK=$(mktemp -d /tmp/bizdata-checksums.XXXXXX)

# Files go in on stdin rather than with -f: the docker fallback's psql runs inside the
# container, where a host path names nothing.
if command -v psql >/dev/null; then
    sql() { psql "$DSN" -X -Aqt "$@"; }
else
    sql() { docker exec -i bizdata-postgres psql -U bizdata -d bizdata -X -Aqt "$@"; }
fi

# --backend local on every load: a shell that has evaluated the terraform exports has
# BIZDATA_DB_BACKEND=aws, and seed.py would otherwise reseed Aurora (scripts/check_tools.py).
seed_with() {
    "$PY" "$1/scripts/seed.py" --seed "$2" --period "$PERIOD" --dsn "$DSN" --backend local >/dev/null
}

restore() {
    status=$?
    seed_with "$REPO" 42 || status=1
    echo "reseeded 42 from this branch"
    rm -rf "$WORK"
    exit "$status"
}
trap restore EXIT

rm -rf "$MAIN_DIR"
mkdir -p "$MAIN_DIR"
git -C "$REPO" archive "$MAIN_REF" | tar -x -C "$MAIN_DIR"

SIX='^(clients|people|engagements|sow_line_items|time_entries|invoices)\|'
failed=0

for seed in $SEEDS; do
    problems=()

    seed_with "$MAIN_DIR" "$seed"
    sql < "$MAIN_DIR/db/checks/checksums.sql" > "$WORK/main.txt"

    seed_with "$REPO" "$seed"
    sql < "$REPO/db/checks/checksums.sql" > "$WORK/run-1.txt"

    # Read between the two loads, while run 1's rows are in. Read as the owner, which
    # bypasses row-level security; as mcp_readonly these would be one caller's rows.
    sql -c "select role, count(*) from engagement_access group by role order by role" > "$WORK/access.txt"
    sql -c "select count(*) from (select engagement_id from engagement_access where role = 'lead'
                                  group by engagement_id having count(*) <> 1) x" > "$WORK/multi-lead.txt"
    sql -c "select count(*) filter (where kind = 'person' and sub = 'person-' || person_id
                                    and person_id in (select id from people)),
                   string_agg(sub || ':' || person_id, ',' order by sub) filter (where kind = 'service')
            from principal_map" > "$WORK/principals.txt"

    seed_with "$REPO" "$seed"
    sql < "$REPO/db/checks/checksums.sql" > "$WORK/run-2.txt"

    # What the staffing says, computed from the assignments rather than from the rows the
    # generator emitted, so a bug in how it emits them cannot agree with itself.
    "$PY" - "$REPO" "$seed" "$PERIOD" > "$WORK/expected.txt" <<'EOF'
import sys
sys.path.insert(0, f"{sys.argv[1]}/scripts")
from generator import SERVICE_PRINCIPALS, _Builder

builder = _Builder(int(sys.argv[2]), sys.argv[3])
builder.run()
pairs = {(a.person_id, a.engagement_id) for a in builder.assignments}
staffed = {a.engagement_id for a in builder.assignments}
print(f"lead|{len(staffed)}")
print(f"service|{len(SERVICE_PRINCIPALS) * len(builder.engagements)}")
print(f"staff|{len(pairs) - len(staffed)}")
print("--")
services = ",".join(f"{sub}:{pid}" for sub, pid in sorted(SERVICE_PRINCIPALS))
print(f"{len(builder.people)}|{services}")
EOF

    if ! diff -q <(grep -E "$SIX" "$WORK/main.txt") <(grep -E "$SIX" "$WORK/run-1.txt") >/dev/null; then
        problems+=("six-table checksums differ from main")
        diff <(grep -E "$SIX" "$WORK/main.txt") <(grep -E "$SIX" "$WORK/run-1.txt") | sed 's/^/    /' || true
    fi
    if ! diff -q "$WORK/run-1.txt" "$WORK/run-2.txt" >/dev/null; then
        problems+=("two runs of this branch differ")
    fi
    if [ "$(grep -c '' "$WORK/run-1.txt")" -ne 8 ]; then
        problems+=("expected 8 checksum rows, got $(grep -c '' "$WORK/run-1.txt")")
    fi
    if ! diff -q <(cat "$WORK/access.txt"; echo "--"; cat "$WORK/principals.txt") "$WORK/expected.txt" >/dev/null; then
        problems+=("access or principal rows do not match the staffing")
        diff <(cat "$WORK/access.txt"; echo "--"; cat "$WORK/principals.txt") "$WORK/expected.txt" | sed 's/^/    /' || true
    fi
    if [ "$(cat "$WORK/multi-lead.txt")" != "0" ]; then
        problems+=("an engagement has more than one lead")
    fi

    access=$(paste -sd' ' "$WORK/access.txt")
    if [ ${#problems[@]} -eq 0 ]; then
        echo "seed $seed  ok    six tables match main, two runs identical, access $access"
    else
        failed=1
        for p in "${problems[@]}"; do
            echo "seed $seed  FAIL  $p"
        done
    fi
done

if [ "$failed" -eq 0 ]; then
    echo "all seeds pass"
else
    echo "FAILED"
fi
exit "$failed"
