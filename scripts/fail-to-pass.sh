#!/usr/bin/env bash
# Tests a PR adds or changes must fail on the old source and pass on the new. See tools/fail_to_pass.py.
# Usage: scripts/fail-to-pass.sh [--base origin/main] [--head HEAD] [--pr N | --pr-body-file FILE] [--summary FILE]
set -u
cd "$(dirname "$0")/.." || exit 2
# Under the memory cap of test.sh, so that temp files in memory count towards it. One pytest run per test file, so
# the limit for the whole run is longer than test.sh's.
export TEST_SH_TIMEOUT="${TEST_SH_TIMEOUT:-7200}"
exec scripts/test.sh --wrap --foreground uv run python tools/fail_to_pass.py --repo . "$@"
