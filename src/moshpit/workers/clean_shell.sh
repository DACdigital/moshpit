#!/bin/sh
# The shell of a read-only role: bash that loads no startup file, so no alias or function of the operator exists.
#
# The CLI sources the operator's rc file into a "shell snapshot", sources that before every Bash call, and runs a
# login shell when there is no snapshot. It has no switch for this. moshpit points CLAUDE_CODE_SHELL at a staged copy
# of this file, named `bash` (the CLI wants that in the path). For every `-c` script of the CLI this:
#   - drops `-l`, so no profile file runs;
#   - starts bash with -p, which ignores BASH_ENV, ENV, SHELLOPTS and functions exported through the env;
#   - and with --norc: bash reads ~/.bashrc even for -c when its stdin is a socket, as it is under the CLI;
#   - removes the `source` and `.` builtins, so neither the CLI's rc line nor its snapshot line loads anything;
#   - sets MOSHPIT_CLEAN_SHELL=1, which moshpit tests before each command (the CLI ignores a shell it rejects).
if [ "${1-}" = -c ]; then
    shift
    [ "${1-}" = -l ] && shift
    _mp_script=$1
    shift
    MOSHPIT_CLEAN_SHELL=1
    export MOSHPIT_CLEAN_SHELL
    exec /bin/bash --norc -p -c "enable -n source .
$_mp_script" "$@"
fi
exec /bin/bash --norc -p "$@"
