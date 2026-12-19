#!/usr/bin/env bash
# The one local check before every push: scripts/prepush.sh [BASE]
# BASE is the ref your branch is compared with: the first argument, else $PREPUSH_BASE, else origin/main.
# PR_BODY_FILE: a file with the PR body (fail-to-pass reads its exemptions); without it the PR is found with gh.
# 1. The static checks CI runs before pytest. 2. The tests related to your diff (not the full suite: CI runs that).
# 3. fail-to-pass. It stops at the first failure and ends with one PASS or FAIL line. It installs nothing.
# The whole run is under the 6 GB scope of scripts/test.sh. Run `git fetch` first so BASE is current.
set -eu
cd "$(dirname "$0")/.."

if [ -z "${PREPUSH_WRAPPED:-}" ]; then
  export PREPUSH_WRAPPED=1
  exec scripts/test.sh --wrap "$0" "$@"
fi

base="${1:-${PREPUSH_BASE:-origin/main}}"
if ! git rev-parse --verify -q "$base^{commit}" >/dev/null; then
  echo "prepush: FAIL base ref '$base' not found (git fetch, or pass another base)" >&2
  exit 1
fi
echo "prepush: base $base ($(git rev-parse --short "$base")), head $(git rev-parse --short HEAD)"

fail() {
  echo "prepush: FAIL at $1" >&2
  exit 1
}

# step NAME CMD...: one line before, stop at the first failure.
step() {
  local name="$1"
  shift
  echo "prepush: step $name"
  "$@" || fail "$name"
}

# Static: the same commands and arguments as .github/workflows/tests.yml, in the same order.
# Not run here: the UI build, Playwright and the lint-imports check (not on main), which need installs.
step "uv sync --locked" uv sync --locked
step "deptry" uv run deptry src tools
step "tracker ids" scripts/check-tracker-ids.sh
step "git config" scripts/check-git-config.sh
step "safe reads" scripts/check-safe-reads.sh
step "ruff" uv run ruff check .
step "mypy" uv run mypy src
step "schema versions" python3 tools/check_schema_versions.py --base "$base"

# Related tests.
echo "prepush: step related tests"
selected="$(python3 tools/select_tests.py --base "$base")" || fail "select related tests"
if [ -z "$selected" ]; then
  echo "prepush: no related tests selected (CI runs the full suite)"
else
  count="$(printf '%s\n' "$selected" | wc -l)"
  echo "prepush: $count related test file(s):"
  printf '%s\n' "$selected" | sed 's/^/  /'
  if [ "$count" -gt 40 ]; then
    echo "prepush: more than 40 files; running them anyway"
  fi
  pt="$(mktemp -d)"
  trap 'rm -rf "$pt"' EXIT
  mapfile -t files < <(printf '%s\n' "$selected")
  scripts/test.sh "${files[@]}" -p no:cacheprovider --basetemp="$pt/pt" || fail "related tests"
fi

# fail-to-pass.
echo "prepush: step fail-to-pass"
if [ -n "${PR_BODY_FILE:-}" ]; then
  scripts/fail-to-pass.sh --base "$base" --pr-body-file "$PR_BODY_FILE" || fail "fail-to-pass"
elif pr="$(gh pr view --json number -q .number 2>/dev/null)" && [ -n "$pr" ]; then
  scripts/fail-to-pass.sh --base "$base" --pr "$pr" || fail "fail-to-pass"
else
  echo "prepush: fail-to-pass skipped: no PR_BODY_FILE and no open PR for this branch (run again once the PR exists)"
fi

echo "prepush: PASS"
