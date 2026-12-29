"""Bash commands that only read.

A planner waited 55 minutes on a gate for a plain read chain. Commands like that go through without a gate. The
check does not try to model bash. It fails closed: anything bash could expand or reinterpret goes to the gate.

* The whole command may use only letters, digits, space, tab and `- _ . / = : , @ + %`, plus single and double
  quotes. Inside quotes any printable ASCII character is plain text except `$`, a backtick and a backslash.
  Everything else goes to the gate: `$ ` \\ { } * ? [ ] ~ ! # ( ) < >`, `&` alone, newline, CR, NUL and non-ASCII
  characters. So there is no glob, expansion, substitution, redirection, comment or loop.
* Only `|`, `&&` and `;` join commands, and each side is checked on its own. `||`, `|&`, `&`, `;;` and empty sides
  are gated.
* The command word must be a listed read command (or `git` with a listed subcommand). Shell keywords and builtins,
  paths to programs and a leading `NAME=value` are gated. Before the subcommand git may have `--no-pager` and
  `--no-optional-locks` only. `git grep` takes the options of a read-only role's list (GIT_OPTIONS).
* Options are checked from an allow list, letter by letter in a combined word (`-Lo`), by exact long name (no GNU
  abbreviations). A value glued to an option is accepted only for options that take a value. `uniq` takes at most
  one operand. Nothing is listed that writes a file or runs a program.
* Paths: an argument that is absolute, starts with `~`, or has a `..` segment goes to the gate. Then every
  path-like word is resolved against the workdir and gated when it leaves the real workdir, so a symlink that
  points outside is gated. The walk is bounded: at most 512 candidate paths per command, and a gate above 40
  symlink expansions in one path or 4096 components in the whole command, so a tree of committed links cannot
  stall the caller. `cd` is always gated: an accepted command must never change the shell's directory. The
  boundary that makes the root-relative check true is the prefix the adapter puts on each Bash call that its
  permission callback lets through in a read-only role (accepted by this guard, matched by the role's allow list,
  or approved by a human once): `builtin cd -- <realpath(workdir)> || exit 1`, then the command on the next
  line, so each part of the command runs in the worktree root whatever the shell's directory was, and nothing
  runs when the root cannot be entered. A read the bundled CLI might allow by itself, without calling the
  callback, would carry no prefix. That was not verified (the CLI is not run in the tests). The adapter sets
  `CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR=1` for read-only roles, so such a call still starts in the
  worktree, but this is defence in depth, not the boundary. For read-only roles the adapter's PreToolUse hook
  takes a command this guard does not accept to the human gate only when it passes an allow list that fails
  closed (`listed_only`): every command word of every part (pipes, `;`, `&&`, `||`, subshells, `$(...)`,
  backticks, process substitution, brace groups) is a listed program (`load_programs`: DEFAULT_PROGRAMS plus what
  a human added; never a builtin or a program that runs its arguments), a path only as `/usr/bin/<listed>` or
  `/bin/<listed>`, and every listed program passes its argument rules. Those rules are allow lists, not deny
  lists: git has no global option but `--no-pager` and `--no-optional-locks`, then a read subcommand (GIT_OPTIONS)
  with its own option list; find has tests and `-print` only; every other listed program has the option list of
  OPTIONS (no output-file option: `sort -o`, `tree -o`, `file -C`; `uniq` has one operand); a part that has only
  redirections and no word is a deny. A role rule (`rule_allows`) covers one simple command only: no `|`, `&`, `;`,
  `<`, `>`, `(`, `{`, `$`, backtick or newline, and every path operand resolves inside the root. A long option is matched by its whole name (an abbreviation is refused), `--opt=value` is checked as
  `--opt`, and a combined short word is split letter by letter. A word the walk cannot place is a deny: also an
  unquoted `#`, `^` or `~` inside a word (a glob with EXTENDED_GLOB). A command over MAX_COMMAND is a deny before
  the walk, and the walk is linear. A role rule matches only up to a word boundary (`git diff*` is not
  `git difftool`) and its command still passes the argument rules. The never-list is compared after lowercasing and
  stripping a trailing version (`python3.12`, `SH`), and holds the shell escapes (pagers, editors, awk, sed ...).
  The hook also denies `cd`, `pushd`, `popd` and `chdir` (`uses_cd`) and any command with `$`, a backtick, a
  backslash, a quote joined to a word, or an unquoted `{`, `*`, `?`, `[` or glued `(` (`build_classes`: the words
  the argument rules check are then the words the program gets). It logs the shape of the denied command (first
  word up to 32 characters, classes, length) as an audit row.
  `diff` is gated when an operand is a directory: it
  compares same-named files inside and follows links there. Options that follow links (grep -R, rg -L,
  find -L/-H/-follow, tree -l, ls -L/-H, diff -r) are not listed. No workdir: gate.
  Accepted limit: a link changed between the check and the run (the sandbox is the second line).
* A command over 8192 characters, with more than 256 words or a word with more than 64 path components, goes to
  the gate before any path is resolved. Candidate paths of an option come only from its value part.
* The agent's shell is the user's `$SHELL`: the guard must hold for bash and zsh. A word that starts with `=`
  (zsh expands `=ls` to a path) goes to the gate.
* Any exception inside the check returns False (gate).
"""

import fnmatch
import itertools
import json
import logging
import os
import re
import shlex
import stat
from html.parser import HTMLParser

from moshpit import shellwords as _shellwords

log = logging.getLogger(__name__)

READ_COMMANDS = {"cat", "ls", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "echo", "pwd",
                 "sort", "uniq", "diff", "stat", "file", "tree", "basename", "dirname", "true", "nl", "cut", "tr"}
GIT_READ = {"log", "show", "diff", "status", "ls-files", "blame", "rev-parse"}
KEYWORDS = {"for", "while", "until", "if", "elif", "else", "fi", "case", "esac", "select", "function", "do", "done",
            "then", "time", "coproc", "eval", "exec", "source", ".", "export", "declare", "typeset", "local",
            "readonly", "set", "unset", "alias", "command", "builtin", "trap", "{", "}", "!", "[[", "in"}
MAX_COMMAND = _shellwords.MAX_COMMAND
MAX_WORDS = 256
MAX_COMPONENTS = 64
MAX_PATHS = 512  # candidate paths per command
MAX_LINKS = 40  # symlink expansions per path, like ELOOP
MAX_STEPS = 4096  # path components walked per command
# Every scan loop in this module must add to WORK, or the linear-work tests cannot see it.
WORK = [0]  # characters and path components looked at so far; tests read it to prove a bound, nothing else does
# The reasons the read guard gives. The guard returns one of these, never a word or a path of the command.
OUTSIDE_DENY = "Outside your workdir: read only files of this project."
TOO_MANY_PATHS = ("The command has too many paths to check. Split it into smaller commands, "
                  "each naming fewer files.")
PATH_UNCHECKABLE = ("A path in the command cannot be checked (a symlink loop, a path with too many parts, or an "
                    "unknown ~user). Use a plain path inside your workdir.")
MAX_FIRST_WORD = 32  # characters of the first word kept in an audit row
CD_WORDS = {"cd", "pushd", "popd", "chdir"}
PLAIN = set("-_./=:,@+%")
QUOTE_BAD = set("$`\\")
# An option that is not listed here sends the command to the gate. Nothing is listed that writes a file or runs
# another program (sort -o, --compress-program, rg --pre, tree -o, file -C, git --ext-diff, find -exec ...).
# Per command: single-letter flags, letters that take a value (the rest of the word), long names, "-20" allowed.
OPTIONS: dict[str, tuple[str, str, str, bool]] = {
    "cat": ("AbeEnstTuv", "", "show-all number-nonblank show-ends number show-nonprinting show-tabs squeeze-blank",
            False),
    "ls": ("1aAbBcCdDfFgGhiklmnNopqQrRsStuUvxXZ", "wTI",
           "all almost-all human-readable recursive reverse size classify directory inode color "
           "group-directories-first time sort long numeric-uid-gid format si hide ignore", False),
    "head": ("qvz", "nc", "lines bytes quiet silent verbose zero-terminated", True),
    "tail": ("qvz", "nc", "lines bytes quiet silent verbose zero-terminated", True),
    "wc": ("lwcmL", "", "lines words bytes chars max-line-length", False),
    "grep": ("EFGPiIvwxcLlonbHhsqraUzZT", "ABCmefd",
             "ignore-case invert-match word-regexp line-regexp count files-with-matches files-without-match "
             "only-matching line-number with-filename no-filename recursive include exclude "
             "exclude-dir max-count context after-context before-context fixed-strings extended-regexp regexp "
             "text quiet no-messages null color colour binary-files byte-offset initial-tab", True),
    "rg": ("iIsSvwxcluoHhqaNnFUp0", "ABCmegtTjMErfd",
           "ignore-case smart-case case-sensitive line-number no-line-number files-with-matches "
           "files-without-match count count-matches only-matching glob iglob type type-not type-list hidden "
           "no-ignore unrestricted max-count max-depth max-filesize context after-context before-context "
           "fixed-strings word-regexp line-regexp invert-match no-heading heading with-filename no-filename "
           "files color json column vimgrep regexp sort sortr null text multiline stats quiet", False),
    "sort": ("bcCdfghiMmnRrsuVz", "kt",
             "reverse numeric-sort unique ignore-case key field-separator version-sort human-numeric-sort "
             "month-sort general-numeric-sort stable ignore-leading-blanks dictionary-order ignore-nonprinting "
             "check merge zero-terminated random-sort", False),
    "uniq": ("cdDiuz", "fsw", "count repeated unique ignore-case skip-fields skip-chars check-chars all-repeated "
             "zero-terminated", False),
    "diff": ("ucbBwiEZatpNqsyT", "UCxXIFLW",
             "unified context brief new-file ignore-case ignore-all-space ignore-space-change "
             "ignore-blank-lines side-by-side report-identical-files text minimal show-c-function color exclude "
             "strip-trailing-cr ignore-matching-lines", False),
    "stat": ("Lftx", "c", "format dereference file-system terse", False),
    "file": ("bhiLsnN0", "m", "brief mime mime-type mime-encoding dereference no-dereference", False),
    "tree": ("aCdfgipnqsuvxDFhNJ", "LPI",
             "dirsfirst noreport charset filelimit prune du gitignore ignore-case matchdirs", False),
    "basename": ("az", "s", "multiple suffix zero", False),
    "dirname": ("z", "", "zero", False),
    "nl": ("", "bdfhilnpsvw", "", False),
    "cut": ("nsz", "bcdf", "bytes characters delimiter fields only-delimited complement zero-terminated "
            "output-delimiter", False),
    "tr": ("cdsCt", "", "complement delete squeeze-repeats truncate-set1", False),
    "find": ("", "", "", False),
    "git": ("pwbszaiNMCceo", "nULSG",
            "oneline stat name-only name-status shortstat numstat graph decorate no-decorate all no-color color "
            "cached staged porcelain short branch patch abbrev-commit pretty format since until after before "
            "author committer grep follow reverse no-merges merges first-parent date relative-date "
            "ignore-all-space ignore-space-change diff-filter abbrev no-patch root show-toplevel verify "
            "abbrev-ref show-prefix line-porcelain stat-width stat-count summary dirstat full-history "
            "simplify-by-decoration topo-order date-order skip max-count min-parents max-parents remotes tags "
            "branches glob exclude is-inside-work-tree is-bare-repository git-dir show-cdup symbolic-full-name "
            "others ignored deleted modified unmerged tabs exclude-standard find-renames find-copies minimal "
            "histogram patience word-diff color-words no-ext-diff untracked-files ignore-submodules "
            "ahead-behind show-stash incremental encoding", True),
}
FIND_OK = {"-P", "-name", "-iname", "-path", "-ipath", "-wholename", "-regex", "-iregex", "-type",
           "-maxdepth", "-mindepth", "-newer", "-mtime", "-mmin", "-atime", "-ctime", "-size", "-perm", "-user",
           "-group", "-empty", "-print", "-print0", "-not", "-and", "-or", "-a", "-o", "-prune",
           "-readable", "-executable", "-samefile", "-lname", "-xtype", "-depth", "-mount", "-xdev"}


def _split(command: str) -> tuple[list[list[str]], list[str]] | None:
    """Words of each `|` / `&&` / `;` part and the joiner after each part, or None when a character is not allowed."""
    parts: list[list[str]] = []
    seps: list[str] = []
    words: list[str] = []
    cur: list[str] | None = None  # the characters of the word being read; None between words
    quote = ""
    i, n = 0, len(command)
    work = WORK
    while i < n:
        work[0] += 1
        c = command[i]
        i += 1
        if quote:
            if c == quote:
                quote = ""
            elif not (c == "\t" or " " <= c < "\x7f") or c in QUOTE_BAD:
                return None
            else:
                cur = cur if cur is not None else []  # always set when the quote opened
                cur.append(c)
        elif c in "'\"":
            quote = c
            if cur is None:
                cur = []
        elif c in " \t" or c in "|&;":
            if cur is not None:
                words.append("".join(cur))
                cur = None
            if c in "|&;":
                nxt = command[i] if i < n else ""
                if c == "|" and nxt in ("|", "&") or c == "&" and (nxt != "&" or command[i + 1:i + 2] in ("&", "|")):
                    return None
                i += c == "&"
                if not words:
                    return None
                parts.append(words)
                seps.append("&&" if c == "&" else c)
                words = []
        elif c.isascii() and (c.isalnum() or c in PLAIN):
            cur = cur if cur is not None else []
            cur.append(c)
        else:
            return None
    if quote:
        return None
    if cur is not None:
        words.append("".join(cur))
    if not words:
        return None
    return [*parts, words], seps


def _path_bad(w: str) -> bool:
    """Absolute, `~` or a `..` segment, also behind `=`, `:` or `,` and glued to a short option."""
    if w.startswith("-") and not w.startswith("--"):
        return "/" in w or "~" in w or ".." in w
    return any(p.startswith(("/", "~")) or ".." in p.split("/") for p in re.split("[=:,]", w))


def _segment_ok(words: list[str]) -> bool:
    cmd, args = words[0], words[1:]
    if cmd in KEYWORDS or "=" in cmd or "/" in cmd or any(_path_bad(w) or w.startswith("=") for w in args):
        return False
    if cmd == "git":  # before the subcommand only GIT_GLOBAL: never -c, -C, --exec-path ...
        while args and args[0] in GIT_GLOBAL:
            args = args[1:]
        if args[:1] == ["grep"]:  # its own list: nothing that opens a pager or reads patterns from a file
            return _operands(GIT_OPTIONS["grep"], args[1:]) is not None
        return bool(args) and args[0] in GIT_READ and _options_ok("git", args[1:])
    return cmd in READ_COMMANDS and _options_ok(cmd, args)


def _operands(spec: tuple[str, str, str, bool], args: list[str], glue: bool = True) -> int | None:
    """How many operands `args` has when every option is on the list `spec` (short letters, short letters that take
    a value, exact long names, `-20` allowed), or None when one is not. A long option is matched by its whole name
    (git, rg and GNU programs take an abbreviation, so an abbreviation is refused); `--name=value` is checked as
    `--name`; a combined word (`-iO./x`) is split and each letter is checked, and the letter of a value takes the
    rest of the word as its value. Every word that starts with `-` must be on the list, also after a `--`, and after
    one every word also counts as an operand. A second `--`
    is refused."""
    flags, values, longs, numeric = spec
    names = set(longs.split())
    operands = 0
    skip = False  # the next word is the value of the last option
    ended = False  # a `--` was seen
    for w in args:
        if w == "--" and not ended:
            ended, skip = True, False
            continue
        dash = w != "-" and w.startswith("-")
        if ended or not dash and not skip:
            operands += 1
        if not dash:
            skip = False
        elif w.startswith("--"):
            if w[2:].partition("=")[0] not in names:
                return None
        elif not (numeric and w[1:].isdigit()):
            for j, ch in enumerate(w[1:], 1):
                if ch in values:  # the rest of the word is the option's value, or the next word is
                    if w[j + 1:]:
                        if not glue:
                            return None
                    else:
                        skip = True
                    break
                if ch not in flags:
                    return None
    return operands


def _options_ok(cmd: str, args: list[str]) -> bool:
    """Every option must be on the command's list; `uniq` may have one operand (a second one is its output file)."""
    cmd = {"egrep": "grep", "fgrep": "grep"}.get(cmd, cmd)
    if cmd not in OPTIONS:  # echo, true, pwd: no option that does more than print
        return True
    if cmd == "find":
        return _find_ok(args)
    # tree reads a value from the next word and then goes on with the letters of this one
    n = _operands(OPTIONS[cmd], args, glue=cmd != "tree")
    return n is not None and (n <= 1 if cmd == "uniq" else True)


def _candidates(cmd: str, w: str) -> set[str]:
    """Pieces of a word that bash or a command may read as a path: the word, `--opt=value` and `a:b` parts, and the
    value glued to a short option (the rest of the word after its first value letter)."""
    bases = {w, w.lstrip("-")}
    if w.startswith("-") and not w.startswith("--"):
        cmd = {"egrep": "grep", "fgrep": "grep"}.get(cmd, cmd)
        values = OPTIONS[cmd][1] if cmd in OPTIONS else ""
        for j, ch in enumerate(w[1:], 1):
            if ch in values:
                bases.add(w[j + 1:])
                break
    out = set(bases)
    for b in bases:
        out.update(re.split("[=:,]", b))
    out.discard("")
    return out


def uses_cd(command: str) -> bool:
    """True when `cd`, `pushd`, `popd` or `chdir` is a word of the command once quotes and backslashes are removed
    (`c''d`, `"cd"`, `c\\d`, `eval cd`, `$(cd a)`). A deny, not a gate: read-only roles never move the shell."""
    text = re.sub(r"[\"'\\{},]", "", command)
    return any(w in CD_WORDS for w in re.split(r"[^A-Za-z0-9_./]+", text))


def _quote_joined(command: str) -> bool:
    """A quote with a word character or another quote right outside it: `'c'd`, `c""d`, `"c"d`, `'c''d'`."""
    def glued(c: str) -> bool:
        return c.isalnum() or c in ("_", "'", '"')

    state = ""
    for i, ch in enumerate(command):
        if state:
            if ch == state:
                state = ""
                if glued(command[i + 1:i + 2]):
                    return True
        elif ch in "'\"":
            state = ch
            if i and glued(command[i - 1]):
                return True
    return False


def _chars(command: str):
    """Each character of the command with a flag that is True inside single or double quotes (the quote characters
    themselves are not yielded)."""
    state = ""
    for ch in command:
        if state:
            if ch == state:
                state = ""
            else:
                yield ch, True
        elif ch in "'\"":
            state = ch
        else:
            yield ch, False


def _has_glob(command: str) -> bool:
    """An unquoted `*`, `?` or `[` (a pathname glob: `find . -e*` can expand to a file named `-exec`), an unquoted
    `^`, or a `#` or `~` that is not the first character of a word (zsh with EXTENDED_GLOB: `find . -delete#` expands
    to `-delete`; a builder's shell snapshot replays the operator's `setopt` lines), or an unquoted `(` glued to
    a word character or to `@ + !` (zsh `c(d|x)`, bash extglob `@(cd)`). Quoted text is plain: no listed program
    runs its arguments as code (see `listed_only`)."""
    prev = ""
    for ch, quoted in _chars(command):
        start = prev == "" or prev in " \t\n;|&(<>)`"  # the first character of a word
        if not quoted and (ch in "*?[^" or ch in "#~" and not start
                           or ch == "(" and prev != "" and (prev.isalnum() or prev in "_@+!")):
            return True
        prev = "x" if quoted else ch
    return False


def build_classes(command: str) -> list[str]:
    """Which ways a command can build a word out of pieces: `$`, a backtick, an unquoted `{`, `\\`, a quote joined
    to a word, and an unquoted glob character (`*`, `?`, `[`). These keep the argument rules of `listed_only` true:
    the words it checks are the words the program gets. Such a command that `read_only_bash` does not accept is
    denied in a read-only role, never asked."""
    found = [("dollar", "$" in command), ("backtick", "`" in command),
             ("brace", any(ch == "{" and not quoted for ch, quoted in _chars(command))),
             ("backslash", "\\" in command), ("quote-join", _quote_joined(command)), ("glob", _has_glob(command))]
    return [name for name, hit in found if hit]


# The allow list of a read-only role. A command that `read_only_bash` does not accept goes to the human gate only
# when every command word of every part is one of these programs and its arguments pass the program's rule. The
# list lives in moshpit's data dir (PROGRAMS_FILE), outside the project repo and the worktrees: agents can neither
# read nor write it. A human adds a program through POST /v1/read-programs.
PROGRAMS_FILE = "read-programs.json"
MAX_PROGRAMS_FILE = 65536
DEFAULT_PROGRAMS = frozenset({"cat", "ls", "head", "tail", "wc", "grep", "rg", "find", "git", "diff", "sort", "uniq",
                              "cut", "tr", "file", "stat", "tree"})  # no jq: `jq -n env` prints the run env
# Builtins and reserved words of bash and zsh. They are not programs: never listed, so always denied.
SHELL_WORDS = frozenset("""
    . : [ [[ ]] ! { } alias autoload bg bind bindkey break builtin bye caller case cd chdir command compadd compctl
    compdef compgen complete compopt compset continue coproc declare dirs disable disown do done echo echotc echoti
    elif else emulate enable esac eval exec exit export false fc fg fi float for foreach function functions getln
    getopts hash history if in integer jobs kill let limit local log logout mapfile noglob nocorrect popd print printf
    pushd pushln pwd r read readarray readonly rehash repeat return sched select set setopt shift shopt source suspend
    test then time times trap true ttyctl type typeset ulimit umask unalias unfunction unhash unlimit unset unsetopt
    until vared wait whence where which while zcompile zformat zle zmodload zparseopts zpty zregexparse zsocket zstyle
    ztcp
    """.split())
# Programs that run a program, code or text from their arguments, open a shell or a pager (`less`, `man` and the
# editors run a shell from inside), or have an option that runs a program with no argument rule here: never listed.
NEVER_PROGRAMS = frozenset("""
    xargs env nice nohup timeout sudo doas su runuser setsid chroot stdbuf ionice taskset flock unbuffer script watch
    parallel strace ltrace gdb busybox sh bash zsh dash ksh mksh csh tcsh fish rbash rksh rzsh pwsh powershell python
    python2 python3 perl ruby irb node deno bun php lua tclsh wish expect awk gawk mawk nawk sed ed ex vi vim nvim
    view vimdiff rview rvim gvim emacs nano less more most man info pager Rscript osascript uv uvx pip pipx pytest
    tox nox npm npx pnpm yarn make cmake ninja cargo go java docker podman kubectl ssh scp rsync curl wget nc ncat
    socat tee dd install cp mv rm ln mkdir chmod chown touch truncate shred open xdg-open tar bsdtar cpio zip unzip
    7z 7za 7zr git-shell nsenter systemd-run bwrap fd fdfind ag ack bat batcat
    nodejs pypy pypy3 ipython luajit ash yash toybox dc m4 sqlite3 setarch unshare setpriv pkexec sudoedit tmux screen
    ldd ftp telnet mail mutt gnuplot julia guile racket sbcl ocaml ghci erl lldb valgrind w3m lynx firejail run-parts
    """.split())
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
# The dynamic loader runs any program given to it: `ld-linux-x86-64.so.2 /bin/sh`, `ld.so`, `ld-2.31.so`.
_LOADER = re.compile(r"ld(-.*)?\.so[.0-9]*|ld-linux.*")


def normal_program(name: str) -> str:
    """A program name as the never-list compares it: lower case without a trailing version (`python3.12`, `PYTHON`,
    `perl5.36`, `python-3`, `python3-12`, `Bash` and `SH` are the interpreters they look like, also on a
    case-insensitive file system)."""
    return re.sub(r"[-.0-9]+$", "", name.lower())


_NEVER_NORMAL = frozenset(normal_program(n) for n in NEVER_PROGRAMS)
_SHELL_NORMAL = frozenset(normal_program(n) for n in SHELL_WORDS)


def _runs_code(name: str) -> bool:
    return normal_program(name) in _NEVER_NORMAL or bool(_LOADER.fullmatch(name.lower()))


def never_listed(name: str) -> bool:
    """True when `name`, as `normal_program` reads it, is a shell word or a program that runs code."""
    return _runs_code(name) or normal_program(name) in _SHELL_NORMAL


def program_refusal(name: str) -> str | None:
    """Why `name` cannot go on the allow list, or None: a bare program name only, never a builtin or a program
    that runs its arguments (compared after `normal_program`)."""
    if not isinstance(name, str) or not name.isascii() or not _NAME.fullmatch(name):
        return "a bare program name only: letters, digits and . _ + -, no path, space or wildcard"
    if normal_program(name) in _SHELL_NORMAL:
        return "a shell builtin or keyword is not a program"
    if _runs_code(name):
        return "this program runs code or other programs from its arguments"
    return None


# git: no global option but these two, then a read subcommand, each with its own option list (the same shape as
# OPTIONS). Everything else is refused, so `-C`, `-c`, `--git-dir`, `--work-tree`, `--exec-path`, `--config-env`,
# `--ext-diff`, `--textconv`, `--output`, `-O`, `--open-files-in-pager` and every abbreviation of a long option are.
GIT_GLOBAL = {"--no-pager", "--no-optional-locks"}
_REV = ("all branches tags remotes glob exclude first-parent no-merges merges reverse max-count skip since until "
        "after before author committer grep abbrev-commit oneline date-order topo-order full-history "
        "simplify-by-decoration min-parents max-parents follow ancestry-path no-walk")
_DIFF = ("stat numstat shortstat name-only name-status summary patch no-patch minimal histogram patience word-diff "
         "color-words color no-color no-ext-diff no-textconv diff-filter find-renames find-copies ignore-all-space "
         "ignore-space-change ignore-blank-lines abbrev stat-width stat-count dirstat raw unified relative "
         "full-index binary")
_LOG = ("puwbzaMCis", "nGS", f"{_REV} {_DIFF} graph decorate no-decorate date relative-date format pretty left-right "
        "boundary cherry-pick cherry-mark source use-mailmap", True)
GIT_OPTIONS: dict[str, tuple[str, str, str, bool]] = {
    "diff": ("puwbzaRMCs", "UGS", f"{_DIFF} cached staged merge-base", False),
    "log": _LOG,
    "show": _LOG,
    "status": ("sbz", "u", "short branch porcelain untracked-files ignored ignore-submodules ahead-behind show-stash "
               "long no-renames renames find-renames null column no-column", False),
    "blame": ("wMCbefpsltn", "L", "porcelain line-porcelain incremental show-name show-number show-email root "
              "first-parent date abbrev since reverse no-progress", False),
    "grep": ("iIvwxEFGPnlLcHhoqaUzpWr", "ABCem", "ignore-case invert-match word-regexp fixed-strings extended-regexp "
             "basic-regexp perl-regexp line-number count files-with-matches files-without-match name-only "
             "only-matching null column no-color color heading break full-name show-function function-context "
             "context after-context before-context max-count and or not all-match quiet untracked cached text "
             "recursive no-recursive", True),
    "ls-files": ("cdmoiuszktvf", "x", "cached deleted modified others ignored stage unmerged killed directory "
                 "empty-directory no-empty-directory exclude-standard full-name error-unmatch eol deduplicate "
                 "exclude abbrev", False),
    "ls-tree": ("drtlz", "", "name-only name-status long full-name full-tree abbrev object-only", False),
    "rev-parse": ("q", "", "show-toplevel show-prefix show-cdup is-inside-work-tree is-bare-repository "
                  "is-inside-git-dir verify short abbrev-ref symbolic-full-name symbolic revs-only no-revs flags "
                  "no-flags git-common-dir show-superproject-working-tree sq quiet branches tags remotes all glob",
                  False),
    "cat-file": ("tspe", "", "batch batch-check batch-all-objects buffer unordered follow-symlinks allow-unknown-type",
                 False),
    "shortlog": ("nsec", "", "numbered summary email committer group since until after before author grep no-merges "
                 "merges all branches tags remotes format", False),
    "describe": ("", "", "tags all always long abbrev exact-match contains first-parent match candidates dirty broken "
                 "exclude", False),
    "rev-list": ("", "n", f"{_REV} count parents children objects left-right cherry-pick cherry-mark boundary header "
                 "timestamp date", True),
    "for-each-ref": ("", "", "format sort count contains no-contains merged no-merged points-at ignore-case", False),
    "show-ref": ("dsq", "", "heads tags verify head hash abbrev dereference quiet", False),
    "merge-base": ("a", "", "all octopus is-ancestor independent fork-point", False),
    "name-rev": ("", "", "name-only tags refs exclude all undefined always no-undefined", False),
}


def load_programs(data_dir: "os.PathLike[str] | str | None") -> tuple[frozenset[str], str | None]:
    """The allow list: the defaults plus the names in PROGRAMS_FILE, and a problem (no file text) when the file is
    refused. A missing file means the defaults. A symlink, a file that is not regular, unreadable or too big, bad
    JSON, any key but `added`, or any name `program_refusal` refuses: the built-in defaults, never a wider list."""
    if not data_dir:
        return DEFAULT_PROGRAMS, None
    path = os.path.join(os.fspath(data_dir), PROGRAMS_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return DEFAULT_PROGRAMS, None
    except OSError as e:
        return DEFAULT_PROGRAMS, "cannot open the file (symlink or unreadable): " + type(e).__name__
    try:
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return DEFAULT_PROGRAMS, "not a regular file"
            raw = f.read(MAX_PROGRAMS_FILE + 1)
        if len(raw) > MAX_PROGRAMS_FILE:
            return DEFAULT_PROGRAMS, "file too big"
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as e:
        return DEFAULT_PROGRAMS, "cannot read the file: " + type(e).__name__
    if not isinstance(data, dict) or set(data) != {"added"} or not isinstance(data["added"], list):
        return DEFAULT_PROGRAMS, "the file must be an object with one key, added: a list of names"
    if any(not isinstance(n, str) or program_refusal(n) for n in data["added"]):
        return DEFAULT_PROGRAMS, "the file lists a name that is not allowed"
    return DEFAULT_PROGRAMS | frozenset(data["added"]), None


def _git_ok(args: list[str]) -> bool:
    """`--no-pager` or `--no-optional-locks`, then a subcommand on GIT_OPTIONS whose options are all on its list."""
    i = 0
    while i < len(args) and args[i] in GIT_GLOBAL:
        i += 1
    spec = GIT_OPTIONS.get(args[i]) if i < len(args) else None
    return spec is not None and _operands(spec, args[i + 1:]) is not None


def _find_ok(args: list[str]) -> bool:
    """Tests and `-print` only. Every word that starts with `-` is on FIND_OK or is a number (`-mtime -3`), so no
    action (`-exec`, `-delete`, `-fprint`, `-ls`, `-printf` ...) and no abbreviation gets through."""
    return all(w in FIND_OK or re.fullmatch(r"-[0-9]+[A-Za-z]?", w) for w in args if w.startswith("-") and len(w) > 1)


_REDIRECT = re.compile(r"<<<|<<|<>|<&|>>|>&|>\||&>>|&>|<|>")


def _simple_commands(command: str) -> list[list[str]] | None:
    """The words of every simple command, quotes and backslashes removed, through every compound form: `| ; & && ||
    |&`, newlines, subshells, `$(...)`, backticks, `<(...)`, `>(...)` and `{ ...; }`. Redirection targets are not
    words. None when a word cannot be placed for certain: `$` other than `$(`, an unquoted glob character, a `(`
    outside command position, an unquoted `{` that is not a group, a comment, a here-document, `$` or a backtick
    inside double quotes, an open quote or an unbalanced bracket."""
    if len(command) > MAX_COMMAND:
        return None
    out: list[list[str]] = []
    # closer, and the outer state: words, word being read, pending redirect, redirection seen in this part; None as
    # word: a subshell, else the substitution is (part of) a word of the outer command
    stack: list[tuple[str, list[str], list[str] | None, bool, bool]] = []
    words: list[str] = []
    cur: list[str] | None = None
    redirect = False  # the next word is a redirection target
    redirected = False  # this part has a redirection (a part with only that has no command word: a deny)
    ran = False  # the part is a subshell or a group: its command is inside

    def add(chars: str) -> None:  # append in place: a word costs its length, not its length squared
        nonlocal cur
        if cur is None:
            cur = []
        cur.extend(chars)

    def open_(closer: str, word: bool) -> None:
        nonlocal words, cur, redirect, redirected, ran
        stack.append((closer, words, (cur if cur is not None else []) if word else None, redirect, redirected))
        words, cur, redirect, redirected, ran = [], None, False, False, False

    def finish() -> None:
        nonlocal cur, redirect
        if cur is not None:
            if not redirect:
                words.append("".join(cur))
            redirect, cur = False, None

    def end() -> bool:
        nonlocal words, redirected, ran
        finish()
        if redirect or redirected and not words and not ran:  # `<x` runs READNULLCMD (a pager) in zsh, `> f` empties a file
            return False
        if words:
            out.append(words)
        words, redirected, ran = [], False, False
        return True

    def at_start() -> bool:
        return not words and cur is None and not redirect

    i, n = 0, len(command)
    work = WORK
    while i < n:
        work[0] += 1
        c, nxt = command[i], command[i + 1:i + 2]
        if c in " \t":
            finish()
        elif c in "\n;|" or c == "&" and nxt != ">":
            if not end():
                return None
        elif c in "<>&":
            if nxt == "(" and c != "&":  # process substitution: a word of the outer command
                finish()
                open_(")", True)
                i += 2
                continue
            if cur is not None and "".join(cur).isdigit() and not redirect:
                cur = None  # an fd number: `2>`
            finish()
            if redirect:
                return None
            m = _REDIRECT.match(command, i)
            if not m or m.group(0) == "<<":
                return None
            redirect = redirected = True
            i = m.end()
            continue
        elif c == "$":
            if nxt != "(":
                return None
            open_(")", True)
            i += 2
            continue
        elif c == "(":
            if not at_start():
                return None
            open_(")", False)
        elif c == ")" or c == "`" and stack and stack[-1][0] == "`":
            if not stack or stack[-1][0] != c or not end():
                return None
            _, words, cur, redirect, redirected = stack.pop()
            ran = cur is None  # a subshell
        elif c == "`":
            open_("`", True)
        elif c == "\\" and any(s[0] == "`" for s in stack):
            return None  # an escaped backtick nests inside backticks
        elif c in "{}" and cur is None and nxt in ("", " ", "\t", "\n", ";", "|", "&", ")"):
            if c == "{" and not at_start():
                return None
            if c == "}" and not end():
                return None
            ran = ran or c == "}"
        elif c in "{}*?[#^" or c == "~" and cur is not None:
            return None  # `#`, `^` and a `~` inside a word are globs when the shell has EXTENDED_GLOB
        elif c == "\\":
            if not nxt:
                return None
            if nxt != "\n":
                add(nxt)
            i += 2
            continue
        elif c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return None
            work[0] += j - i
            add(command[i + 1:j])
            i = j + 1
            continue
        elif c == '"':
            j, text = i + 1, []
            while j < n and command[j] != '"':
                work[0] += 1
                if command[j] in "$`":
                    return None
                if command[j] == "\\" and command[j + 1:j + 2] in ("$", "`", '"', "\\", "\n"):
                    j += 1
                    if command[j] == "\n":
                        j += 1
                        continue
                text.append(command[j])
                j += 1
            if j >= n:
                return None
            add("".join(text))
            i = j + 1
            continue
        else:
            add(c)
        i += 1
    if stack or not end():
        return None
    return out


def rule_pattern_match(pattern: str, text: str) -> bool:
    """Does the pattern of a role rule (`git diff*` of `Bash(git diff*)`) cover `text`? A trailing `*` after a
    literal prefix matches only up to a word boundary: `git diff*` covers `git diff` and `git diff --stat`, not
    `git difftool -x ./script`. (A pattern with another wildcard keeps plain fnmatch.)"""
    if not fnmatch.fnmatchcase(text, pattern):
        return False
    prefix = pattern[:-1]
    if pattern.endswith("*") and prefix and not prefix[-1].isspace() and not any(c in prefix for c in "*?["):
        return len(text) == len(prefix) or text[len(prefix)] in " \t\n"
    return True


def _rule_match(rules: list[str], text: str) -> bool:
    """Does a role rule (`Bash` or `Bash(pattern*)`, as in the role's allow list) cover `text`?"""
    for r in rules:
        if r == "Bash" or r.startswith("Bash(") and r.endswith(")") and rule_pattern_match(r[5:-1], text):
            return True
    return False


def _args_ok(words: list[str]) -> bool:
    """The argument rule of the program the part runs: git has its own per-subcommand lists, every other program
    with an entry in OPTIONS (all of the default list) takes only the options on it. A program without an entry
    (one a human added) has no rule."""
    cmd = words[0].rsplit("/", 1)[-1]
    return _git_ok(words[1:]) if cmd == "git" else _options_ok(cmd, words[1:])


def _program_ok(words: list[str], programs: frozenset[str] | set[str]) -> bool:
    name = words[0]
    if "/" in name:  # only a listed program in a system directory: /usr/bin/cat, /bin/ls
        m = re.fullmatch(r"/(?:usr/)?bin/([^/]+)", name)
        if not m:
            return False
        name = m.group(1)
    if name not in programs or never_listed(name):
        return False
    return _args_ok([name, *words[1:]])


_COMPOUND = frozenset("|&;<>\n(){}`$")


def _real_inside(root: str, p: str, budget: list[int]) -> bool:
    """Does the path `p` (`~` taken as the home directory first) resolve, symlinks followed, inside the real
    `root`? A path that does not exist yet resolves through its existing parent. A symlink loop, too many links or
    too many components, `~user` and any error: False."""
    if p == "~" or p.startswith("~/"):
        p = os.path.expanduser(p)
    if p.startswith("~"):
        return False
    real = _resolve("/", p[1:], budget) if p.startswith("/") else _resolve(root, p, budget)
    return real is not None and (real == root or real.startswith(root + os.sep))


def _operands_inside(words: list[str], root: str) -> bool:
    """Every word after the program, and each path-like piece of it (`--opt=value`, `a:b`, a value glued to a short
    option), resolves inside `root`: an absolute, `~` or `..` operand that leaves it, a link out of it."""
    cands = [(words[0], p) for w in words[1:] for p in _candidates(words[0], w)]
    if len(cands) > MAX_PATHS:
        return False
    budget = [MAX_STEPS]
    return all(p.count("/") < MAX_COMPONENTS and _real_inside(root, p, budget) for _, p in cands)


def rule_allows(rules: list[str], command: str, workdir: str | None) -> bool:
    """May a role rule (`Bash(git diff*)`, `Bash(uv run*)`, `Bash`) let `command` run with no gate? Only one simple
    command: no `|`, `&`, `;`, `||`, `&&`, redirection, subshell, group, `$` or newline (a rule matches the text with
    fnmatch, where `*` spans all of those, so `git diff && sort -o a b` matched `git diff*`); it passes the argument
    rules of its program (`git diff --output=x` and `git -C d log` never do); and every path operand resolves inside
    the real workdir (see `_operands_inside`). No workdir, no rule."""
    try:
        if not workdir or not rules or len(command) > MAX_COMMAND or _COMPOUND & set(command):
            return False
        if not _rule_match(rules, command):
            return False
        parts = _simple_commands(command)
        if not parts or len(parts) != 1:
            return False
        return _args_ok(parts[0]) and _operands_inside(parts[0], os.path.realpath(workdir))
    except Exception:  # fail closed
        return False


def listed_only(command: str, programs: frozenset[str] | set[str], rules: list[str] | None = None,
                workdir: str | None = None) -> bool:
    """True when a read-only role may send `command` to the human gate (or to its own rules): every command word of
    every part (`_simple_commands`) is a listed program whose arguments pass its rule, or one role rule covers the
    command (`rule_allows`: a single simple command with its paths inside `workdir`). A command over MAX_COMMAND is
    refused before any walk, rules or not. Any exception: False."""
    try:
        if len(command) > MAX_COMMAND:
            return False
        parts = _simple_commands(command)
        if not parts:
            return False
        return rule_allows(rules or [], command, workdir) or all(_program_ok(p, programs) for p in parts)
    except Exception:  # fail closed
        return False


HOME_MARK = "\x01"  # stands for the home path in the shell view, so that view keeps the length the agent sent


def resolved_denied(text: str, deny_read: tuple[str, ...], workdir: str | None, limit: int = MAX_COMMAND,
                    shell_text: str | None = None) -> str | None:
    """A denied path that a word of `text` reaches once resolved: `~` as the home directory, `.`, `..` and `//`
    collapsed, symlinks followed (a path that does not exist yet resolves through its existing parent), relative
    words against the real workdir. Returns a fixed reason (OUTSIDE_DENY for a denied path, PATH_UNCHECKABLE for a
    word that cannot be resolved: a symlink loop, too many links or components, TOO_MANY_PATHS past the limits),
    never a word or a path: the word goes to the server log. A `~user` word is expanded, then checked; one that
    stays unexpanded (an unknown user) is refused. The words are those of the text and those the shell would read (quotes and
    backslashes removed). Past MAX_PATHS words or MAX_STEPS components the command is refused too: a path that is
    not checked is not let through. A text past `limit` (MAX_COMMAND unless the caller expanded the command and sized
    the bound for that) is refused before any walk. The shell words come from `shell_text` (default `text`): the
    command as sent, with `$HOME` replaced by HOME_MARK, so it is parsed within MAX_COMMAND. A shell view that is
    over the cap is a refusal, never an empty view. HOME_MARK is the home path again in each word; a leading `~` is
    expanded in the walk below."""
    shell_text = text if shell_text is None else shell_text
    if len(text) > limit or len(shell_text) > MAX_COMMAND:
        return TOO_MANY_PATHS
    deny = {p.rstrip("/") for p in deny_read if p} | {os.path.realpath(p).rstrip("/") for p in deny_read if p}
    root = os.path.realpath(workdir) if workdir else None
    budget = [MAX_STEPS]
    pieces = re.compile(r"[^\s;|&<>()'\"`=:,]+")
    home = os.path.expanduser("~")
    shell = [x for part in _simple_commands(shell_text) or [] for w in part
             for x in pieces.findall(w.replace(HOME_MARK, home))]
    # The rule: one more view, always. The words of the raw command and of the expanded text with every quote and
    # backslash removed, as the shell would join them. It only adds candidate paths, so it only fails closed.
    unquote = str.maketrans("", "", "'\"\\")

    def stripped(s: str) -> str:  # `\<newline>` goes first; `$'` and `$"` are quotes
        return s.replace("\\\n", "").replace("$'", "'").replace('$"', '"').translate(unquote)

    joined = pieces.findall(stripped(shell_text.replace(HOME_MARK, home))) + pieces.findall(stripped(text))
    words = list(dict.fromkeys(pieces.findall(text) + shell + joined))
    if len(words) > MAX_PATHS:
        return TOO_MANY_PATHS
    for w in words:
        w = w.lstrip("-")
        if w.startswith("~"):
            w = os.path.expanduser(w)
            if w.startswith("~"):
                log.warning("read guard: unknown ~user word %r", w)
                return PATH_UNCHECKABLE
        if not w:
            continue
        if not w.startswith("/") and root is None:
            continue
        if w.count("/") >= MAX_COMPONENTS:
            log.warning("read guard: path with too many components %r", w)
            return PATH_UNCHECKABLE
        real = _resolve("/", w[1:], budget) if w.startswith("/") else _resolve(root or "/", w, budget)
        if real is None:
            if budget[0] < 0:
                return TOO_MANY_PATHS
            log.warning("read guard: path cannot be resolved %r", w)
            return PATH_UNCHECKABLE
        for d in deny:
            if real == d or real.startswith(d + os.sep):
                log.warning("read guard: denied path %r", d)
                return OUTSIDE_DENY
    return None


def command_shape(command: str, classes: list[str]) -> dict:
    """What is safe to log of a denied command: its first word (only when it is a plain word), the classes and the
    length. Never the text or a path."""
    m = re.match(r"[A-Za-z0-9_.\-]+(?=\s|$)", command.lstrip())
    return {"first_word": m.group(0)[:MAX_FIRST_WORD] if m else "?", "classes": classes, "length": len(command)}


def _resolve(root: str, p: str, budget: list[int]) -> str | None:
    """The real path of `p` under `root` (already real), walking the components by hand. None when the walk needs
    more than MAX_LINKS symlink expansions, or the command as a whole more than MAX_STEPS components (`budget`)."""
    todo = p.split("/")[::-1]
    cur, links = root, 0
    while todo:
        WORK[0] += 1
        budget[0] -= 1
        if budget[0] < 0:
            return None
        c = todo.pop()
        if c in ("", "."):
            continue
        if c == "..":
            cur = os.path.dirname(cur)
            continue
        nxt = os.path.join(cur, c)
        if os.path.islink(nxt):
            links += 1
            if links > MAX_LINKS:
                return None
            target = os.readlink(nxt)
            if target.startswith("/"):
                cur = "/"
            todo.extend(target.split("/")[::-1])
        else:
            cur = nxt
    return cur


def _paths_ok(parts: list[list[str]], root: str) -> bool:
    """Resolve every path-like word against the workdir (no `cd` gets here); none may leave the real workdir, and
    `diff` may not name a directory. At most MAX_PATHS candidates, and a bounded walk (see `_resolve`)."""
    cands = [(words[0], p) for words in parts for w in words[1:] for p in _candidates(words[0], w)]
    if len(cands) > MAX_PATHS:
        return False
    budget = [MAX_STEPS]
    for cmd, p in cands:
        real = _resolve(root, p, budget)
        if real is None or not (real == root or real.startswith(root + os.sep)):
            return False
        if cmd == "diff" and os.path.isdir(real):
            return False
    return True


def read_forms(command: str) -> list[str]:
    """Each part of a command `read_only_bash` accepts, as a deny rule may name it: quotes removed, and git also
    with any choice and order of its GIT_GLOBAL options."""
    split = _split(command)
    out = []
    for words in split[0] if split else []:
        out.append(shlex.join(words))
        if words[0] == "git":
            rest = words[1:]
            found = set()
            while rest and rest[0] in GIT_GLOBAL:
                found.add(rest[0])
                rest = rest[1:]
            out.extend(shlex.join([*words[:1], *pick, *rest])
                       for n in range(len(found) + 1) for pick in itertools.permutations(sorted(found), n))
    return out


def read_only_bash(command: str, workdir: str | None = None) -> bool:
    """True when every part of the command only reads, and every path stays inside `workdir` (no workdir: gate)."""
    try:
        if not workdir or len(command) > MAX_COMMAND:
            return False
        split = _split(command)
        if split is None:
            return False
        parts = split[0]
        if sum(len(p) for p in parts) > MAX_WORDS or any(w.count("/") >= MAX_COMPONENTS for p in parts for w in p):
            return False
        root = os.path.realpath(workdir)
        return all(_segment_ok(p) for p in parts) and _paths_ok(parts, root)
    except Exception:  # fail closed
        return False


class _TextOf(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head"}
    BLOCK = {"p", "div", "section", "article", "header", "footer", "nav", "main", "aside", "ul", "ol", "table",
             "tr", "form", "fieldset", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr", "li", "dt", "dd", "pre",
             "blockquote", "figure", "figcaption", "label", "button", "option"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag == "li":
            self.out.append("- ")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.out.append("#" * int(tag[1]) + " ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        a = dict(attrs)
        for k in ("alt", "placeholder", "aria-label"):
            if a.get(k):
                self.out.append(f" [{k}: {a[k]}] ")
        if tag == "input" and a.get("value"):
            self.out.append(f" [value: {a['value']}] ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    """Visible text of an HTML page, one block per line, for agents that only need to read it."""
    p = _TextOf()
    p.feed(html)
    p.close()
    lines = (" ".join(x.split()) for x in "".join(p.out).splitlines())
    return "\n".join(x for x in lines if x)
