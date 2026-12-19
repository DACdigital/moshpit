#!/usr/bin/env bash
# Tests a PR adds or changes must fail on the old source and pass on the new. See tools/fail_to_pass.py.
# Usage: scripts/fail-to-pass.sh [--base origin/main] [--head HEAD] [--pr N | --pr-body-file FILE] [--summary FILE]
set -u
cd "$(dirname "$0")/.." || exit 2
exec uv run python tools/fail_to_pass.py --repo . "$@"
