#!/usr/bin/env bash
# Fail on a bare `.read_text(` in src/ outside safe_read.py and the files in scripts/safe-reads-allowlist.txt
# (one `path: reason` per line, `#` starts a comment). Use read_text_safe from moshpit.safe_read instead.
# Usage: scripts/check-safe-reads.sh [root]   (root defaults to the repo)
set -u
root="${1:-$(dirname "$0")/..}"
cd "$root" || exit 2
list=scripts/safe-reads-allowlist.txt
allowed=()
if [ -f "$list" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    path="${line%%:*}"; reason="${line#*:}"
    if [ "$path" = "$line" ] || [ -z "${reason//[[:space:]]/}" ]; then
      echo "$list: '$line' needs 'path: reason'"; exit 2
    fi
    allowed+=("$path")
  done < "$list"
fi
excludes=(--exclude=safe_read.py --exclude-dir=__pycache__)
hits=$(grep -rnF '.read_text(' src --include='*.py' "${excludes[@]}") ; rc=$?
if [ "$rc" -gt 1 ]; then echo "safe-reads check could not run (grep exit $rc)"; exit 2; fi
bad=""
while IFS= read -r hit; do
  [ -z "$hit" ] && continue
  f="${hit%%:*}"
  skip=0
  for a in "${allowed[@]+"${allowed[@]}"}"; do [ "$f" = "$a" ] && skip=1; done
  [ "$skip" -eq 0 ] && bad+="$hit"$'\n'
done <<< "$hits"
if [ -n "$bad" ]; then
  printf '%s' "$bad"
  echo "bare .read_text( in src/: use read_text_safe from moshpit.safe_read, or add the file to $list with a reason"
  exit 1
fi
