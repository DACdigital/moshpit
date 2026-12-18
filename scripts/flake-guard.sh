#!/usr/bin/env bash
# Flake guard: run the tests a change adds or edits several times in a row.
#
# Finds the test files that differ from the merge base with origin/main
# (added, copied, modified or renamed; deleted files are skipped) and runs
# pytest on them N times. There are no retries: a failure in any run fails
# the script. If no test file changed, it exits 0 without running anything.
#
# Limits:  only test files (test_*.py, *_test.py) trigger the guard. A change
#          to a shared helper (conftest, fakes, flow_env, run_env) does not.
#          The unit is the file: a changed test function reruns its whole file.
#          Only committed changes count (HEAD against the merge base).
#
# Usage:   scripts/flake-guard.sh [runs]        (default 5)
# Env:     FLAKE_GUARD_BASE   base ref, default origin/main
#          FLAKE_GUARD_FILES  space-separated test files; skips git detection
#                             (for a local dry run)
# Needs enough git history to find the merge base (CI: fetch-depth 0).
set -euo pipefail

runs="${1:-5}"
base="${FLAKE_GUARD_BASE:-origin/main}"

if [ -n "${FLAKE_GUARD_FILES:-}" ]; then
  # shellcheck disable=SC2206
  files=(${FLAKE_GUARD_FILES})
else
  merge_base="$(git merge-base "$base" HEAD)"
  mapfile -t files < <(
    git diff --name-only --diff-filter=ACMR "$merge_base" HEAD -- 'tests/' \
      | grep -E '(^|/)test_[^/]*\.py$|_test\.py$' || true
  )
fi

if [ "${#files[@]}" -eq 0 ]; then
  echo "flake-guard: no test files changed, skipping"
  exit 0
fi

echo "flake-guard: ${#files[@]} test file(s), $runs runs each"
printf '  %s\n' "${files[@]}"

for i in $(seq 1 "$runs"); do
  echo "flake-guard: run $i of $runs"
  # A new seed each run, printed because -q hides pytest-randomly's header.
  seed=$((RANDOM * 32768 + RANDOM))
  echo "flake-guard: randomly seed $seed"
  # One pytest call per file so each file's duration is printed.
  for f in "${files[@]}"; do
    start=$SECONDS
    uv run pytest -q -p no:cacheprovider --randomly-seed="$seed" "$f"
    echo "flake-guard: $f took $((SECONDS - start))s"
  done
done
echo "flake-guard: all $runs runs passed"
