#!/bin/sh
# Starts the Claude CLI with ONLY the names moshpit allow-lists; every other name is absent, not empty.
#
# The SDK starts its CLI with {**os.environ, **options.env} and cannot remove a name, and moshpit never changes
# os.environ. So the SDK runs this wrapper as the CLI. moshpit passes it, in options.env:
#   MOSHPIT_CHILD_CLI   the absolute path of the real CLI (resolved by moshpit, never looked up here)
#   MOSHPIT_CHILD_KEEP  the names to pass on, separated by spaces; their values are in this env
# The wrapper rebuilds the env from those names alone with `env -i` and execs the CLI, so its own input and every
# inherited name are gone. It reads no file but its own /proc entry. It runs env, setsid and, for the namespace below,
# bwrap, id and unshare, each by its absolute path. The name check keeps `eval` safe.
# One name is never passed on: ANTHROPIC_API_KEY. The CLI gives its env to every command an agent starts, so the key
# goes to the CLI on descriptor 3 instead (a here-document), which the CLI reads before it starts any command.
# Its own variables all start with _mp_, so a name that is passed on (cli, keep, name, value, count) never collides.
_mp_cli=$MOSHPIT_CHILD_CLI
_mp_keep=$MOSHPIT_CHILD_KEEP
case $_mp_cli in
/*) ;;
*) echo "moshpit: no absolute path for the CLI" >&2; exit 127 ;;
esac
set -- "$_mp_cli" "$@"
# A run starts inside a PID namespace of its own (runspace.py), so that nothing it starts outlives it. Its /dev is its
# own too, with new terminals. Of the host's devices it keeps shared memory, virtualisation and the GPU, where present.
if [ -n "${MOSHPIT_CHILD_NS-}" ]; then
    if [ "$(/usr/bin/id -u)" = 0 ]; then
        # As root, bwrap covers parts of a /proc it mounts, and the kernel then refuses the /proc of the CLI's own
        # sandbox. So unshare mounts it.
        set -- -- /usr/bin/unshare --mount-proc -- "$@"
    else
        set -- --proc /proc -- "$@"
    fi
    for _mp_x in /dev/shm /dev/kvm /dev/dri /dev/kfd /dev/dxg /dev/nvidia*; do
        set -- --dev-bind-try "$_mp_x" "$_mp_x" "$@"
    done
    set -- "$MOSHPIT_CHILD_NS" --die-with-parent --unshare-pid --dev-bind / / --dev /dev "$@"
fi
# The CLI gets a session of its own, without the terminal of the server: it could switch Ctrl-C off there. setsid keeps
# the pid, by which moshpit holds the run, unless this process leads its group: then it already has a session of its
# own. macOS has no setsid; no run starts there. The usage check of a seat has no namespace: no agent works in it.
_mp_group=
if [ -x /usr/bin/setsid ]; then
    { read -r _mp_x _mp_x _mp_x _mp_x _mp_group _mp_x <"/proc/$$/stat"; } 2>/dev/null
    [ "$_mp_group" = "$$" ] || set -- /usr/bin/setsid "$@"
fi
_mp_count=$#
_mp_key_given=
for _mp_name in $_mp_keep; do
    case $_mp_name in
    '' | [!A-Za-z_]* | *[!A-Za-z0-9_]* | _mp_*) continue ;;
    ANTHROPIC_API_KEY)
        _mp_key_given=1
        continue
        ;;
    esac
    if eval "[ \"\${$_mp_name+set}\" = set ]"; then
        eval "_mp_value=\${$_mp_name}"
        set -- "$@" "$_mp_name=$_mp_value"
    fi
done
if [ -n "$_mp_key_given" ]; then
    # dash makes a pipe of this. Some shells make a deleted file in TMPDIR, so that is this wrapper's own folder, which
    # agents cannot read. The CLI's TMPDIR is already among the pairs.
    TMPDIR=${0%/*}
    exec 3<<_mp_key
$ANTHROPIC_API_KEY
_mp_key
    set -- "$@" CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR=3
fi
# the pairs were added at the end: move the CLI and its flags behind them
while [ "$_mp_count" -gt 0 ]; do
    set -- "$@" "$1"
    shift
    _mp_count=$((_mp_count - 1))
done
exec /usr/bin/env -i "$@"
