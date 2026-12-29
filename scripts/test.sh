#!/usr/bin/env bash
# The one way to run the tests, locally and in CI: scripts/test.sh [pytest args...]
# Extra args go to pytest, so `scripts/test.sh tests/test_x.py -k y` works.
# Tests run in one process; TEST_SH_WORKERS=<n> (CI: 4) or your own -n <n> starts pytest-xdist workers.
# Each test ends after 120 s; the whole run ends after TEST_SH_TIMEOUT seconds (default 1800, exit 124).
# The temp folder of the run is in memory when there is room, else on disk, and is deleted (tools/tmpfolder.py).
# When `systemd-run --user` works, the run is also capped at 6 GB of memory, so a runaway test cannot take the machine
# down. Where it does not work (CI containers), the run is direct; the CI runner has its own limits.
set -eu
cd "$(dirname "$0")/.."

limit="${TEST_SH_TIMEOUT:-1800}"
temp=()
foreground=()
if [ "${1:-}" = "--wrap" ]; then
  # scripts/test.sh --wrap [--foreground] CMD [ARGS...]: run CMD (not pytest) under the same scope and timeout.
  # --foreground is for a CMD started from inside another wrap: it stays in that run's process group, so that stopping
  # the outer run stops it too.
  shift
  if [ "${1:-}" = "--foreground" ]; then
    foreground=(--foreground)
    shift
  fi
  cmd=("$@")
else
  # One process by default (-n 0): several agents on one machine must not each start 4 workers. CI sets
  # TEST_SH_WORKERS=4. An -n / --numprocesses argument from the caller wins over TEST_SH_WORKERS.
  workers=(-n "${TEST_SH_WORKERS:-0}")
  for arg in "$@"; do
    case "$arg" in
      -n|-n[0-9]*|-n=*|--numprocesses|--numprocesses=*) workers=() ;;
    esac
  done
  # The temp folder: tools/tmpfolder.py makes it (memory or disk), replaces @TMP@ and deletes it afterwards.
  # A --basetemp from the caller wins: no folder is made then.
  temp=(--basetemp=@TMP@/pt)
  for arg in ${PYTEST_ADDOPTS:-} "$@"; do
    case "$arg" in
      --basetemp|--basetemp=*) temp=() ;;
    esac
  done
  cmd=(uv run pytest --timeout=120 --durations=25 "${workers[@]}" "${temp[@]}" "$@")
fi
if command -v timeout >/dev/null 2>&1; then
  if [ "${#temp[@]}" -gt 0 ]; then
    # --foreground: the run stays in our process group; tmpfolder.py stops what is left of it.
    cmd=(python3 tools/tmpfolder.py timeout --foreground "$limit" "${cmd[@]}")
  else
    cmd=(timeout "${foreground[@]}" "$limit" "${cmd[@]}")
  fi
elif [ "${#temp[@]}" -gt 0 ]; then
  cmd=(python3 tools/tmpfolder.py "${cmd[@]}")
fi

# Already capped? Then do not nest a second scope. Yes when the caller says so (TEST_SH_IN_SCOPE=1), or when the
# leaf cgroup of this process has a numeric memory.max of 6G or less. A tmux, VS Code or terminal scope has
# memory.max "max" (no cap), so it does not count. TEST_SH_CGROUP_FILE and TEST_SH_CGROUP_ROOT only exist so a
# test can fake /proc/self/cgroup and /sys/fs/cgroup.
in_scope() {
  [ -n "${TEST_SH_IN_SCOPE:-}" ] && return 0
  local line path max
  line="$(head -n 1 "${TEST_SH_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null || true)"
  case "$line" in
    0::/*) path="${line#0::}" ;;
    *) return 1 ;;
  esac
  max="$(head -n 1 "${TEST_SH_CGROUP_ROOT:-/sys/fs/cgroup}${path}/memory.max" 2>/dev/null || true)"
  case "$max" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$max" -le 6442450944 ]
}

if ! in_scope && command -v systemd-run >/dev/null 2>&1 \
    && systemd-run --user --scope -- true >/dev/null 2>&1; then
  echo "test.sh: scope (6G memory cap)" >&2
  exec systemd-run --user --scope -p MemoryMax=6G -p OOMPolicy=continue -- env TEST_SH_IN_SCOPE=1 "${cmd[@]}"
fi
echo "test.sh: direct" >&2
exec "${cmd[@]}"
