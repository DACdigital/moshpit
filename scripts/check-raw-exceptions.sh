#!/usr/bin/env bash
# Fail when code in src/moshpit puts raw exception text in a response or an event. The rules and the allowlist
# format are in scripts/check_raw_exceptions.py; the allowlist is scripts/raw-exceptions-allowlist.txt.
# Usage: scripts/check-raw-exceptions.sh [root]   (root defaults to the repo)
set -u
exec python3 -I "$(dirname "$0")/check_raw_exceptions.py" "${1:-$(dirname "$0")/..}"
