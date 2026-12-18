#!/usr/bin/env bash
# Fail on a bare `.read_text(` or `.read_bytes().decode(` in src/ outside safe_read.py and the files in scripts/safe-reads-allowlist.txt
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
# A bare read is `.read_text(` or `.read_bytes().decode(`, however it is spaced or broken over lines. Comments and
# strings are not code, so they never match (the Python tokenizer sees code only).
hits=$(python3 -I - <<'PY'
import io, pathlib, tokenize

SKIP = pathlib.Path("src/moshpit/safe_read.py")
for f in sorted(pathlib.Path("src").rglob("*.py")):
    if f == SKIP or "__pycache__" in f.parts:
        continue
    with f.open("rb") as fh:
        toks = [t for t in tokenize.tokenize(fh.readline)
                if t.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)]
    for i, t in enumerate(toks[:-1]):
        if t.string != "." or toks[i + 1].type != tokenize.NAME:
            continue
        name, nxt = toks[i + 1].string, [x.string for x in toks[i + 2:i + 7]]
        if (name == "read_text" and nxt[:1] == ["("]) or (
                name == "read_bytes" and nxt[:5] == ["(", ")", ".", "decode", "("]):
            print(f"{f}:{toks[i + 1].start[0]}: .{name}")
PY
); rc=$?
if [ "$rc" -ne 0 ]; then echo "safe-reads check could not run (exit $rc)"; exit 2; fi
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
  echo "bare read in src/: use read_text_safe from moshpit.safe_read, or add the file to $list with a reason"
  exit 1
fi
