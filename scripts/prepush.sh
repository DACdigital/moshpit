#!/usr/bin/env bash
# The one local check before every push: scripts/prepush.sh [--full] [--ci-set] [BASE]
# BASE is the ref your branch is compared with: the first argument, else $PREPUSH_BASE, else origin/main.
# The default is short: 1. the static checks CI runs before pytest; 2. the repo guard tests, the tests that read the
# source tree, and the tests of the files you touched (the changed test files and test_<module>.py).
# --full adds: every test that imports a changed module, fail-to-pass, and the guard check. CI runs all three on a pull
# request, so use it when you cannot wait for CI. PR_BODY_FILE: a file with the PR body (fail-to-pass and the guard
# check read their exemptions from it); without it the PR is found with gh.
# --ci-set: when more than 10 runs wait on GitHub, the tests are the ones CI picks for the pull request
# (tools/ci_select.py, chosen from the commits), with 4 workers. At most 2 such runs at once on the machine; with no
# free slot after 5 minutes the short tests run and you push anyway. Else it changes nothing.
# It stops at the first failure and ends with one PASS or FAIL line.
# It installs nothing beyond `uv sync --locked` (which writes .venv). It does not fetch: BASE is compared as it is
# now, so run `git fetch` first when origin/main may have moved.
# The whole run is under the 6 GB scope of scripts/test.sh. Run from any directory.
# What it leaves to CI, and says so on the last line: a PASS with "short", "skipped" or "unmapped" is not a full check.
# - Tests are chosen by tools/select_tests.py from the diff, the uncommitted files included.
# - A changed file with no test (ui/, conftest.py, pyproject, a module no test names) is listed as unmapped.
# - The UI build, Playwright for a screen no test file names, and audit.yml are not run here.
set -eu

# An absolute path to this script, taken before the cd: $0 may be relative to the directory we were started in.
# pwd -P resolves a symlinked start path to the real directory, so the repo root below is the real one.
self="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
cd "$(dirname "$self")/.."

# The first call opens the 6 GB scope and runs this script again inside it. The marker is an argument, not an
# environment variable, so nothing inherited from a parent shell can skip the scope.
if [ "${1:-}" != "--in-scope" ]; then
  case " $* " in  # the CI set can be the whole suite, and the wait for a slot counts too
    *" --ci-set "*) export TEST_SH_TIMEOUT="${TEST_SH_TIMEOUT:-3600}" ;;
  esac
  exec scripts/test.sh --wrap bash "$self" --in-scope "$@"
fi
shift

full=""
ci_set=""
base=""
for arg in "$@"; do
  case "$arg" in
    --full) full=1 ;;
    --ci-set) ci_set=1 ;;
    -*) echo "prepush: FAIL unknown option $arg" >&2; exit 1 ;;
    *) base="$arg" ;;
  esac
done
base="${base:-${PREPUSH_BASE:-origin/main}}"
if ! git rev-parse --verify -q "$base^{commit}" >/dev/null; then
  echo "prepush: FAIL base ref '$base' not found (git fetch, or pass another base)" >&2
  exit 1
fi
echo "prepush: base $base ($(git rev-parse --short "$base")), head $(git rev-parse --short HEAD)"

fail() {
  echo "prepush: FAIL at $1" >&2
  exit 1
}

# A step line ends with the time it started.
stamp() {
  printf 'prepush: %s (%(%H:%M:%S)T)\n' "$1" -1
}

# step NAME CMD...: one line before, stop at the first failure.
step() {
  local name="$1"
  shift
  stamp "step $name"
  "$@" || fail "$name"
}

# Static: the same commands and arguments as .github/workflows/tests.yml. The checks run in sorted order, not in CI's
# order. Every scripts/check-*.sh runs, so a check added for CI runs here too.
# Not run here: the UI build and audit.yml.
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
step "lint-imports" uv run lint-imports
step "schema versions" python3 tools/check_schema_versions.py --base "$base"

# What the PASS line has to admit.
skipped=()
unmapped_count=0

# The tests that hold the repo's own rules and read the source tree, whatever changed.
guards=(
  tests/test_bind_sources.py
  tests/test_check_raw_exceptions.py
  tests/test_command_routes.py
  tests/test_commands_store.py
  tests/test_forge_no_env_scan.py
  tests/test_git_pinned_calls.py
  tests/test_gitsafe_hygiene.py
  tests/test_hygiene.py
  tests/test_link_safe_writes.py
  tests/test_mirror_import.py
  tests/test_module_state.py
  tests/test_one_git_runner.py
  tests/test_process_import_guard.py
  tests/test_project_command_guard.py
  tests/test_safe_read.py
  tests/test_safe_spec_writers.py
  tests/test_safe_yaml.py
)

# One of the 2 slots for a CI set on this machine; fd $lock holds it until this script ends.
take_slot() {
  local dir="${XDG_RUNTIME_DIR:-$HOME/.cache}" deadline=$((SECONDS + ${PREPUSH_SLOT_WAIT:-300})) n
  mkdir -p "$dir" || return 1
  while :; do
    for n in 1 2; do
      exec {lock}>>"$dir/moshpit-ci-set-$n.lock" || return 1
      flock -n "$lock" && return 0
      exec {lock}>&-
    done
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 5
  done
}

ci_run=""
if [ -n "$ci_set" ]; then
  waiting="$(gh run list --status queued --limit 50 --json databaseId -q length 2>/dev/null)" || waiting=""
  case "$waiting" in
    ''|*[!0-9]*) echo "prepush: --ci-set: gh cannot say how many runs wait; the short tests run" ;;
    *)
      if [ "$waiting" -le 10 ]; then
        echo "prepush: --ci-set: $waiting runs wait on GitHub (10 or fewer); the short tests run"
      elif take_slot; then
        ci_run=1
      else
        echo "prepush: --ci-set: no free slot; the short tests run, push anyway"
      fi ;;
  esac
fi

# Tests of the change: the touched files' own, or with --full every test that imports them too.
if [ -n "$ci_run" ]; then stamp "step tests (CI set)"; else stamp "step tests"; fi
select=(python3 tools/select_tests.py --base "$base")
[ -n "$full" ] || select+=(--own)
plan="$("${select[@]}")" || fail "select tests"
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

for path in "${unmapped[@]+"${unmapped[@]}"}"; do
  echo "prepush: unmapped: $path"
done
unmapped_count="${#unmapped[@]}"
dirty_note="uncommitted changes included"
untested=0

if [ -n "$ci_run" ]; then

chosen="$(mktemp)"
GITHUB_OUTPUT="$chosen" GITHUB_STEP_SUMMARY="" python3 -m tools.ci_select --base "$base" || true
read -ra files <<<"$(sed -n 's/^files=//p' "$chosen")"  # empty: every test, as in CI
rm -f "$chosen"
# the choice is made from the commits: an uncommitted file is covered only when every test runs
if [ "${#files[@]}" -gt 0 ]; then
  dirty_note="uncommitted changes NOT in the CI set"
  untested="${#dirty[@]}"
fi

fi

if [ "${#dirty[@]}" -gt 0 ]; then
  echo "prepush: $dirty_note (${#dirty[@]} files): ${dirty[*]}"
fi

if [ -n "$ci_run" ]; then

TEST_SH_WORKERS=4 scripts/test.sh "${files[@]+"${files[@]}"}" -p no:cacheprovider {lock}>&- || fail "tests"

else

if [ "${#files[@]}" -eq 0 ]; then
  echo "prepush: no related tests selected (the merge queue runs the full suite)"
  skipped+=("no related tests")
else
  word=files
  [ "${#files[@]}" -eq 1 ] && word=file
  echo "prepush: ${#files[@]} related test $word:"
  printf '  %s\n' "${files[@]}"
  if [ "${#files[@]}" -gt 40 ]; then
    echo "prepush: more than 40 files; running them anyway"
  fi
fi
run=("${files[@]+"${files[@]}"}")
for guard in "${guards[@]}"; do
  [ -f "$guard" ] && [[ " ${files[*]-} " != *" $guard "* ]] && run+=("$guard")
done
if [ "${#run[@]}" -gt 0 ]; then
  scripts/test.sh "${run[@]}" -p no:cacheprovider || fail "tests"
fi

fi

if [ -n "$full" ]; then

# fail-to-pass.
stamp "step fail-to-pass"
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
stamp "step guard mutation"
mutation=(uv run python -m tools.guard_mutation --base "$base")
if [ -n "${PR_BODY_FILE:-}" ]; then mutation+=(--pr-body-file "$PR_BODY_FILE"); elif [ -n "${pr:-}" ]; then mutation+=(--pr "$pr"); fi
rc=0
"${mutation[@]}" || rc=$?
case "$rc" in 0) ;; 3) skipped+=("guard mutation incomplete") ;; *) fail "guard mutation" ;; esac

fi

notes=()
if [ -z "$full" ]; then
  if [ -n "$ci_run" ]; then
    notes+=("CI set: fail-to-pass is left to CI, guard mutation to the nightly run")
  else
    notes+=("short: importing tests and fail-to-pass are left to CI, guard mutation to the nightly run")
  fi
fi
if [ "${#skipped[@]}" -gt 0 ]; then
  list="${skipped[0]}"
  for item in "${skipped[@]:1}"; do list="$list, $item"; done
  notes+=("skipped: $list")
fi
if [ "$untested" -gt 0 ]; then
  word=files
  [ "$untested" -eq 1 ] && word=file
  notes+=("not tested: $untested uncommitted $word")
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
