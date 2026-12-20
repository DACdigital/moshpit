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

# Allowed keys, exact (git lowercases section and key names; subsection names keep their case).
# A pattern may use * for the subsection (a remote or branch name). Keys that run a command or redirect git
# (core.fsmonitor, hooksPath, sshCommand, pager, editor, worktree, remote.*.uploadpack, ...) are not here on purpose.
allowed=(
  core.repositoryformatversion core.filemode core.bare core.logallrefupdates   # written by `git init`
  core.ignorecase core.precomposeunicode core.symlinks                          # probed by `git init` or `git clone`
  gc.auto                       # written by actions/checkout
  extensions.worktreeconfig     # turns on per-worktree config, which is checked below
  "remote.*.url" "remote.*.fetch" "remote.*.pushurl"   # `git clone`, `git remote add`
  "branch.*.remote" "branch.*.merge" "branch.*.rebase" # upstream tracking
)
# config.worktree may also hold a per-worktree identity, and the sparse checkout keys actions/checkout writes.
# Any user.* value is allowed there because it only applies to that one worktree and cannot reach the shared config.
allowed_worktree=("${allowed[@]}" user.name user.email core.sparsecheckout core.sparsecheckoutcone index.sparse)

bad=()
# check_file <file> <allowed pattern>...: appends every key of <file> that matches no pattern to bad.
check_file() {
  local file="$1" keys key pat ok
  shift
  # --name-only prints each key once per value; sort -u makes the report short.
  keys=$(git config --file "$file" --list --name-only 2>&1) || {
    echo "check-git-config: cannot read $file: $keys"; exit 2; }
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    ok=0
    for pat in "$@"; do
      # shellcheck disable=SC2254
      case "$key" in $pat) ok=1; break ;; esac
    done
    [ "$ok" -eq 1 ] || bad+=("$key  (in $file)")
  done < <(printf '%s\n' "$keys" | sort -u)
}

check_file "$cfg" "${allowed[@]}"
for wcfg in "$common/config.worktree" "$common"/worktrees/*/config.worktree; do
  [ -f "$wcfg" ] && check_file "$wcfg" "${allowed_worktree[@]}"
done

if [ "${#bad[@]}" -gt 0 ]; then
  echo "check-git-config: $common holds keys that are not allowed:"
  printf '  %s\n' "${bad[@]}"
  echo "A shared repo config must hold no identity. Remove them with \`git config --file $cfg --unset-all <key>\`;"
  echo "find what wrote them (a test or a script that ran \`git config\` without -C <tmp>)."
  exit 1
fi
