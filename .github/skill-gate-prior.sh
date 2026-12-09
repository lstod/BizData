#!/usr/bin/env bash
# Step 12 (prior) of skill-gate.yml. An earlier decision for KEY is read from two places: the
# skill-gate-<KEY> decision artifacts, and the job logs of earlier skill-gate runs, because
# re-running a workflow run deletes the earlier attempt's artifacts while its job logs stay.
set -euo pipefail
: "${KEY:?}" "${GITHUB_REPOSITORY:?}" "${RUN_ID:?}" "${GH_TOKEN:?}"
CEVAL_DIR="${CEVAL_DIR:-ceval}"
PYTHON="${PYTHON:-python}"
API="${GITHUB_API_URL:-https://api.github.com}"
mkdir -p prior prior-logs

# Downloads go through curl, not gh api: newer gh refuses to write a response that holds terminal
# escape sequences, and every job log holds ANSI colour codes.
fetch() {
  curl -fsSL --retry 2 -H "Authorization: Bearer ${GH_TOKEN}" -H 'Accept: application/vnd.github+json' \
    "${API}/repos/${GITHUB_REPOSITORY}/$1" -o "$2"
}

gh api --paginate "repos/${GITHUB_REPOSITORY}/actions/artifacts?name=skill-gate-${KEY}&per_page=100" \
  --jq '.artifacts[] | select(.expired | not) | "\(.id) \(.workflow_run.id)"' > prior-artifacts.txt
while read -r id run; do
  fetch "actions/artifacts/${id}/zip" "prior-${id}.zip"
  mkdir -p "prior/${run}"
  unzip -q -o "prior-${id}.zip" -d "prior/${run}"
  rm "prior-${id}.zip"
done < prior-artifacts.txt
echo "$(wc -l < prior-artifacts.txt) earlier decision artifact(s) for this content"
"${PYTHON}" "${CEVAL_DIR}/scripts/decide.py" prior --key "${KEY}" --dir prior

gh api --paginate "repos/${GITHUB_REPOSITORY}/actions/workflows/skill-gate.yml/runs?event=pull_request&per_page=100" \
  --jq ".workflow_runs[] | select(.id != ${RUN_ID} and (.created_at | fromdateiso8601) > (now - 89 * 86400)) | .id" > prior-runs.txt
: > prior-jobs.txt
while read -r run; do
  gh api --paginate "repos/${GITHUB_REPOSITORY}/actions/runs/${run}/jobs?filter=all&per_page=100" \
    --jq '.jobs[] | select(any(.steps[]?; .name == "decide" and .conclusion == "failure")) | "\(.run_id) \(.id) \(.run_attempt)"' >> prior-jobs.txt
done < prior-runs.txt
echo "$(wc -l < prior-runs.txt) earlier run(s) in the last 89 days, $(wc -l < prior-jobs.txt) job(s) whose decide step failed"
while read -r run job attempt; do
  fetch "actions/jobs/${job}/logs" "prior-logs/${job}.txt"
  if grep -qF "covered true, key ${KEY}" "prior-logs/${job}.txt" && grep -qF "skill-gate: fail (exit 1)" "prior-logs/${job}.txt"; then
    echo "an earlier run for this exact content fired (run ${run}); re-running cannot clear it"
    echo "  read from the job log of run ${run}, attempt ${attempt} (job ${job})"
    exit 1
  fi
done < prior-jobs.txt
echo "skill-gate: no earlier failed decision for this content in any job log"
