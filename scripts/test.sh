#!/usr/bin/env bash
# The one way to run the tests, locally and in CI: scripts/test.sh [pytest args...]
# Extra args go to pytest, so `scripts/test.sh tests/test_x.py -k y` works.
# Each test ends after 120 s; the whole run ends after TEST_SH_TIMEOUT seconds (default 1800, exit 124).
# When `systemd-run --user` works, the run is also capped at 6 GB of memory, so a runaway test cannot take the machine
# down. Where it does not work (CI containers), the run is direct; the CI runner has its own limits.
set -eu
cd "$(dirname "$0")/.."

limit="${TEST_SH_TIMEOUT:-1800}"
cmd=(uv run pytest --timeout=120 --durations=25 "$@")
if command -v timeout >/dev/null 2>&1; then
  cmd=(timeout "$limit" "${cmd[@]}")
fi

# Already inside a systemd transient scope under the user manager (for example a caller's own `systemd-run --scope`)?
# Then do not nest a second one. TEST_SH_CGROUP_FILE only exists so a test can fake /proc/self/cgroup.
in_scope() {
  [ -n "${TEST_SH_IN_SCOPE:-}" ] && return 0
  local line
  line="$(head -n 1 "${TEST_SH_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null || true)"
  case "$line" in
    */user@*.service/*.scope) return 0 ;;
  esac
  return 1
}

if ! in_scope && command -v systemd-run >/dev/null 2>&1 \
    && systemd-run --user --scope -- true >/dev/null 2>&1; then
  echo "test.sh: scope (6G memory cap)" >&2
  exec systemd-run --user --scope -p MemoryMax=6G -p OOMPolicy=continue -- env TEST_SH_IN_SCOPE=1 "${cmd[@]}"
fi
echo "test.sh: direct" >&2
exec "${cmd[@]}"
