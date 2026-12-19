#!/usr/bin/env bash
# Fail when an HTTP route or an API error puts raw exception text in a response or event inside src/moshpit:
# str(e), str(exc), str(err), str(error), repr(e), f"{e}", f"{exc}", f"{err}" and detail=str(.
# A response or an event can leave the machine: the exception's own text can carry paths, tokens and other
# secrets with it. Put a clean message in its place: the error's code or type, or a fixed sentence.
# Allowlist: scripts/raw-exceptions-allowlist.txt, one `path:pattern: reason` per line, `#` starts a comment.
# Usage: scripts/check-raw-exceptions.sh [root]   (root defaults to the repo)
set -u
root="${1:-$(dirname "$0")/..}"
cd "$root" || exit 2
list=scripts/raw-exceptions-allowlist.txt
allowed=()
if [ -f "$list" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    path="${line%%:*}"; rest="${line#*:}"
    pattern="${rest%%:*}"; reason="${rest#*:}"
    if [ "$path" = "$line" ] || [ "$pattern" = "$rest" ] || [ -z "${reason//[[:space:]]/}" ]; then
      echo "$list: '$line' needs 'path:pattern: reason'"; exit 2
    fi
    allowed+=("$path|$pattern")
  done < "$list"
fi
pat='str\((e|exc|err|error)\)|repr\((e|exc|err|error)\)|detail=str\(|\{(e|exc|err)\}'
hits=$(grep -rnE "$pat" src/moshpit --include='*.py' --exclude-dir=__pycache__)
rc=$?
if [ "$rc" -eq 1 ]; then hits=""; rc=0; fi  # no hits: nothing to check
if [ "$rc" -ne 0 ]; then echo "raw-exceptions check could not run (grep exit $rc)"; exit 2; fi
bad=""
while IFS= read -r hit; do
  [ -z "$hit" ] && continue
  f="${hit%%:*}"; rest="${hit#*:}"
  text="${rest#*:}"
  skip=0
  for a in "${allowed[@]+"${allowed[@]}"}"; do
    [ "${a%%|*}" = "$f" ] || continue
    case "$text" in *"${a#*|}"*) skip=1; break ;; esac
  done
  [ "$skip" -eq 0 ] && bad+="$hit"$'\n'
done <<< "$hits"
if [ -n "$bad" ]; then
  printf '%s' "$bad"
  echo "raw exception text in a response or event: put a clean message in its place (the error's code or type, or a fixed sentence), or add the file:pattern to $list with a reason"
  exit 1
fi