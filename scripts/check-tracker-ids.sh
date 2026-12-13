#!/usr/bin/env bash
# Fail when code, tests or config mention a tracker id. Product ids (D-n, T-n, AP-n, R-n) are fine.
set -u
cd "$(dirname "$0")/.."
grep -rnE '(MOSH|MOCK)-[0-9]+|\(L-[0-9]+\)|\bL-[0-9]+:' \
  src tests ui/src pyproject.toml .github .pre-commit-config.yaml scripts \
  --exclude-dir=node_modules --exclude-dir=dist --exclude-dir=__pycache__
rc=$?
if [ "$rc" -eq 0 ]; then echo "tracker ids found (see above); describe the behaviour instead"; exit 1; fi
if [ "$rc" -ne 1 ]; then echo "tracker id check could not run (grep exit $rc)"; exit 2; fi
