#!/bin/sh
# Starts the Claude CLI with ONLY the names moshpit allow-lists; every other name is absent, not empty.
#
# The SDK starts its CLI with {**os.environ, **options.env} and cannot remove a name, and moshpit never changes
# os.environ. So the SDK runs this wrapper as the CLI. moshpit passes it, in options.env:
#   MOSHPIT_CHILD_CLI   the absolute path of the real CLI (resolved by moshpit, never looked up here)
#   MOSHPIT_CHILD_KEEP  the names to pass on, separated by spaces; their values are in this env
# The wrapper rebuilds the env from those names alone with `env -i` and execs the CLI, so its own input and every
# inherited name are gone. It reads nothing from a file and runs nothing but env. The name check keeps `eval` safe.
cli=$MOSHPIT_CHILD_CLI
keep=$MOSHPIT_CHILD_KEEP
case $cli in
/*) ;;
*) echo "moshpit: no absolute path for the CLI" >&2; exit 127 ;;
esac
set -- "$cli" "$@"
count=$#
for name in $keep; do
    case $name in
    '' | [!A-Za-z_]* | *[!A-Za-z0-9_]*) continue ;;
    esac
    if eval "[ \"\${$name+set}\" = set ]"; then
        eval "value=\${$name}"
        set -- "$@" "$name=$value"
    fi
done
# the pairs were added at the end: move the CLI and its flags behind them
while [ "$count" -gt 0 ]; do
    set -- "$@" "$1"
    shift
    count=$((count - 1))
done
exec /usr/bin/env -i "$@"
