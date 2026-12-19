#!/usr/bin/env bash
# Fail when the repo's shared git config (the .git/config of `git rev-parse --git-common-dir`, which every
# worktree uses) holds user.name, user.email or any key outside the allow list below.
# A repo-wide identity is how every commit from every worktree got the same wrong author once.
# Usage: scripts/check-git-config.sh [dir]   (dir defaults to the repo this script is in)
# Exit: 0 clean, 1 a key is not allowed, 2 the check could not run.
set -u
dir="${1:-$(dirname "$0")/..}"
common=$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || {
  echo "check-git-config: $dir is not in a git repository"; exit 2; }
cfg="$common/config"
[ -f "$cfg" ] || { echo "check-git-config: no $cfg"; exit 2; }

# Allowed key prefixes (git lowercases section and key names; subsection names keep their case).
# One per line: prefix, then why it is there.
allowed=(
  "core."                       # written by `git init`: repositoryformatversion, filemode, bare, logallrefupdates
  "remote."                     # written by `git clone` and `git remote add`: url, fetch, pushurl
  "branch."                     # upstream tracking: written by `git clone`, `git branch --track`, `git push -u`
  "extensions.worktreeconfig"   # turns on per-worktree config; a worktree's own identity belongs in config.worktree
)

# --name-only prints each key once per value; sort -u makes the report short.
keys=$(git config --file "$cfg" --list --name-only 2>&1) || {
  echo "check-git-config: cannot read $cfg: $keys"; exit 2; }
bad=()
while IFS= read -r key; do
  [ -n "$key" ] || continue
  ok=0
  for prefix in "${allowed[@]}"; do
    case "$key" in "$prefix"*) ok=1; break ;; esac
  done
  [ "$ok" -eq 1 ] || bad+=("$key")
done < <(printf '%s\n' "$keys" | sort -u)

if [ "${#bad[@]}" -gt 0 ]; then
  echo "check-git-config: $cfg holds keys that are not allowed:"
  printf '  %s\n' "${bad[@]}"
  echo "A shared repo config must hold no identity. Remove them with \`git config --file $cfg --unset-all <key>\`;"
  echo "find what wrote them (a test or a script that ran \`git config\` without -C <tmp>)."
  exit 1
fi
