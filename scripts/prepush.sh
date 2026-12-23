#!/usr/bin/env bash
# The one local check before every push: scripts/prepush.sh [BASE]
# BASE is the ref your branch is compared with: the first argument, else $PREPUSH_BASE, else origin/main.
# PR_BODY_FILE: a file with the PR body (fail-to-pass reads its exemptions); without it the PR is found with gh.
# 1. The static checks CI runs before pytest. 2. The tests related to your diff (not the full suite: CI runs that).
# 3. fail-to-pass. It stops at the first failure and ends with one PASS or FAIL line.
# It installs nothing beyond `uv sync --locked` (which writes .venv). It does not fetch: BASE is compared as it is
# now, so run `git fetch` first when origin/main may have moved.
# The whole run is under the 6 GB scope of scripts/test.sh. Run from any directory.
# What it leaves to CI, and says so on the last line: a PASS with "skipped" or "unmapped" is not a full check.
# - Related tests are chosen by tools/select_tests.py from the diff, the uncommitted files included. Only tests that
#   import a changed module, or name a changed file, are chosen. A test that reaches a changed module through other
#   modules is not chosen: CI finds it.
# - A changed file with no test (ui/, conftest.py, pyproject, a module no test names) is listed as unmapped.
# - The UI build, Playwright, audit.yml and the lint-imports check are not run here.
set -eu

# An absolute path to this script, taken before the cd: $0 may be relative to the directory we were started in.
# pwd -P resolves a symlinked start path to the real directory, so the repo root below is the real one.
self="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
cd "$(dirname "$self")/.."

# The first call opens the 6 GB scope and runs this script again inside it. The marker is an argument, not an
# environment variable, so nothing inherited from a parent shell can skip the scope.
if [ "${1:-}" != "--in-scope" ]; then
  exec scripts/test.sh --wrap bash "$self" --in-scope "$@"
fi
shift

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

# Static: the same commands and arguments as .github/workflows/tests.yml. The checks run in sorted order, not in CI's
# order. Every scripts/check-*.sh runs, so a check added for CI runs here too.
# Not run here: the UI build, Playwright, the lint-imports check (not on main) and audit.yml.
step "uv sync --locked" uv sync --locked
step "deptry" uv run deptry src tools
checks=()
while IFS= read -r check; do
  [ -f "$check" ] && checks+=("$check")
done < <(shopt -s nullglob; printf '%s\n' scripts/check-*.sh | LC_ALL=C sort)
[ "${#checks[@]}" -gt 0 ] || fail "no scripts/check-*.sh found"
for check in "${checks[@]}"; do
  step "$check" "$check"
done
step "ruff" uv run ruff check .
step "mypy" uv run mypy src
step "schema versions" python3 tools/check_schema_versions.py --base "$base"

# What the PASS line has to admit.
skipped=()
unmapped_count=0

# Related tests.
echo "prepush: step related tests"
plan="$(python3 tools/select_tests.py --base "$base")" || fail "select related tests"
files=()
unmapped=()
dirty=()
while IFS= read -r line; do
  case "$line" in
    '') ;;
    "unmapped: "*) unmapped+=("${line#unmapped: }") ;;
    "dirty: "*) dirty+=("${line#dirty: }") ;;
    *) files+=("$line") ;;
  esac
done <<<"$plan"

if [ "${#dirty[@]}" -gt 0 ]; then
  echo "prepush: uncommitted changes included (${#dirty[@]} files): ${dirty[*]}"
fi
for path in "${unmapped[@]+"${unmapped[@]}"}"; do
  echo "prepush: unmapped: $path"
done
unmapped_count="${#unmapped[@]}"

if [ "${#files[@]}" -eq 0 ]; then
  echo "prepush: no related tests selected (CI runs the full suite)"
  skipped+=("no related tests")
else
  word=files
  [ "${#files[@]}" -eq 1 ] && word=file
  echo "prepush: ${#files[@]} related test $word:"
  printf '  %s\n' "${files[@]}"
  if [ "${#files[@]}" -gt 40 ]; then
    echo "prepush: more than 40 files; running them anyway"
  fi
  # A short base: a deep TMPDIR makes the AF_UNIX socket paths of some tests too long.
  pt="$(mktemp -d "${PREPUSH_TMP_BASE:-/tmp}/prepush.XXXXXX")"
  trap 'rm -rf "$pt"' EXIT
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
  skipped+=("fail-to-pass")
fi

# Guard mutation: each guard the branch adds under src/ is removed in a scratch copy; a guard no related test notices
# fails the run (exit 1). Guards over a cap, or that cannot be mutated, are named and counted as skipped (exit 3).
echo "prepush: step guard mutation"
mutation=(uv run python -m tools.guard_mutation --base "$base")
if [ -n "${PR_BODY_FILE:-}" ]; then mutation+=(--pr-body-file "$PR_BODY_FILE"); elif [ -n "${pr:-}" ]; then mutation+=(--pr "$pr"); fi
rc=0
"${mutation[@]}" || rc=$?
case "$rc" in 0) ;; 3) skipped+=("guard mutation incomplete") ;; *) fail "guard mutation" ;; esac

notes=()
if [ "${#skipped[@]}" -gt 0 ]; then
  list="${skipped[0]}"
  for item in "${skipped[@]:1}"; do list="$list, $item"; done
  notes+=("skipped: $list")
fi
if [ "$unmapped_count" -gt 0 ]; then
  word=files
  [ "$unmapped_count" -eq 1 ] && word=file
  notes+=("unmapped: $unmapped_count $word; CI covers them")
fi
if [ "${#notes[@]}" -eq 0 ]; then
  echo "prepush: PASS"
else
  result="${notes[0]}"
  for item in "${notes[@]:1}"; do result="$result; $item"; done
  echo "prepush: PASS ($result)"
fi
