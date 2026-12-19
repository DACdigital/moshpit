#!/bin/sh
# Starts the Claude CLI with ONLY the names moshpit allow-lists; every other name is absent, not empty.
#
# The SDK starts its CLI with {**os.environ, **options.env} and cannot remove a name, and moshpit never changes
# os.environ. So the SDK runs this wrapper as the CLI. moshpit passes it, in options.env:
#   MOSHPIT_CHILD_CLI   the absolute path of the real CLI (resolved by moshpit, never looked up here)
#   MOSHPIT_CHILD_KEEP  the names to pass on, separated by spaces; their values are in this env
# The wrapper rebuilds the env from those names alone with `env -i` and execs the CLI, so its own input and every
# inherited name are gone. It reads nothing from a file and runs nothing but env. The name check keeps `eval` safe.
# Its own variables all start with _mp_, so a name that is passed on (cli, keep, name, value, count) never collides.
_mp_cli=$MOSHPIT_CHILD_CLI
_mp_keep=$MOSHPIT_CHILD_KEEP
case $_mp_cli in
/*) ;;
*) echo "moshpit: no absolute path for the CLI" >&2; exit 127 ;;
esac
set -- "$_mp_cli" "$@"
_mp_count=$#
for _mp_name in $_mp_keep; do
    case $_mp_name in
    '' | [!A-Za-z_]* | *[!A-Za-z0-9_]* | _mp_*) continue ;;
    esac
    if eval "[ \"\${$_mp_name+set}\" = set ]"; then
        eval "_mp_value=\${$_mp_name}"
        set -- "$@" "$_mp_name=$_mp_value"
    fi
done
# the pairs were added at the end: move the CLI and its flags behind them
while [ "$_mp_count" -gt 0 ]; do
    set -- "$@" "$1"
    shift
    _mp_count=$((_mp_count - 1))
done
exec /usr/bin/env -i "$@"
