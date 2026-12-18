"""Bash commands that only read.

A planner waited 55 minutes on a gate for a plain read chain. Commands like that go through without a gate. The
check does not try to model bash. It fails closed: anything bash could expand or reinterpret goes to the gate.

* The whole command may use only letters, digits, space, tab and `- _ . / = : , @ + %`, plus single and double
  quotes. Inside quotes any printable ASCII character is plain text except `$`, a backtick and a backslash.
  Everything else goes to the gate: `$ ` \\ { } * ? [ ] ~ ! # ( ) < > ;`, `&` alone, newline, CR, NUL and non-ASCII
  characters. So there is no glob, expansion, substitution, redirection, comment, loop or `;`.
* Only `|` and `&&` join commands, and each side is checked on its own. `||`, `|&`, `&` and empty sides are gated.
* The command word must be a listed read command (or `git` with a listed subcommand). Shell keywords and builtins,
  paths to programs and a leading `NAME=value` are gated.
* Options are checked from an allow list, letter by letter in a combined word (`-Lo`), by exact long name (no GNU
  abbreviations). A value glued to an option is accepted only for options that take a value. `uniq` takes at most
  one operand. Nothing is listed that writes a file or runs a program.
* Paths: an argument that is absolute, starts with `~`, or has a `..` segment goes to the gate, and so does `cd`
  to such a path (or `cd` without a path). Accepted limit: this is a text check. A symlink inside the worktree
  that points outside is still followed; the deny-read hook and the Bash sandbox are the second line.
* Any exception inside the check returns False (gate).
"""

import re
from html.parser import HTMLParser

READ_COMMANDS = {"cat", "ls", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "echo", "pwd", "cd",
                 "sort", "uniq", "diff", "stat", "file", "tree", "basename", "dirname", "true", "nl", "cut", "tr"}
GIT_READ = {"log", "show", "diff", "status", "ls-files", "blame", "rev-parse"}
KEYWORDS = {"for", "while", "until", "if", "elif", "else", "fi", "case", "esac", "select", "function", "do", "done",
            "then", "time", "coproc", "eval", "exec", "source", ".", "export", "declare", "typeset", "local",
            "readonly", "set", "unset", "alias", "command", "builtin", "trap", "{", "}", "!", "[[", "in"}
PLAIN = set("-_./=:,@+%")
QUOTE_BAD = set("$`\\")
# An option that is not listed here sends the command to the gate. Nothing is listed that writes a file or runs
# another program (sort -o, --compress-program, rg --pre, tree -o, file -C, git --ext-diff, find -exec ...).
# Per command: single-letter flags, letters that take a value (the rest of the word), long names, "-20" allowed.
OPTIONS: dict[str, tuple[str, str, str, bool]] = {
    "cat": ("AbeEnstTuv", "", "show-all number-nonblank show-ends number show-nonprinting show-tabs squeeze-blank",
            False),
    "ls": ("1aAbBcCdDfFgGhHiklLmnNopqQrRsStuUvxXZ", "wTI",
           "all almost-all human-readable recursive reverse size classify directory inode color "
           "group-directories-first time sort long numeric-uid-gid format si dereference hide ignore", False),
    "head": ("qvz", "nc", "lines bytes quiet silent verbose zero-terminated", True),
    "tail": ("qvz", "nc", "lines bytes quiet silent verbose zero-terminated", True),
    "wc": ("lwcmL", "", "lines words bytes chars max-line-length", False),
    "grep": ("EFGPiIvwxcLlonbHhsqrRaUzZT", "ABCmefd",
             "ignore-case invert-match word-regexp line-regexp count files-with-matches files-without-match "
             "only-matching line-number with-filename no-filename recursive dereference-recursive include exclude "
             "exclude-dir max-count context after-context before-context fixed-strings extended-regexp regexp "
             "text quiet no-messages null color colour binary-files byte-offset initial-tab", True),
    "rg": ("iIsSvwxcluoHhqaNnFLUp0", "ABCmegtTjMErfd",
           "ignore-case smart-case case-sensitive line-number no-line-number files-with-matches "
           "files-without-match count count-matches only-matching glob iglob type type-not type-list hidden "
           "no-ignore unrestricted max-count max-depth max-filesize context after-context before-context "
           "fixed-strings word-regexp line-regexp invert-match no-heading heading with-filename no-filename "
           "files color json column vimgrep regexp sort sortr null text multiline follow stats quiet", False),
    "sort": ("bcCdfghiMmnRrsuVz", "kt",
             "reverse numeric-sort unique ignore-case key field-separator version-sort human-numeric-sort "
             "month-sort general-numeric-sort stable ignore-leading-blanks dictionary-order ignore-nonprinting "
             "check merge zero-terminated random-sort", False),
    "uniq": ("cdDiuz", "fsw", "count repeated unique ignore-case skip-fields skip-chars check-chars all-repeated "
             "zero-terminated", False),
    "diff": ("ucbBwiEZatpNqrsyT", "UCxXIFLW",
             "unified context brief recursive new-file ignore-case ignore-all-space ignore-space-change "
             "ignore-blank-lines side-by-side report-identical-files text minimal show-c-function color exclude "
             "strip-trailing-cr ignore-matching-lines", False),
    "stat": ("Lftx", "c", "format dereference file-system terse", False),
    "file": ("bhiLsnN0", "fm", "brief mime mime-type mime-encoding dereference no-dereference", False),
    "tree": ("aCdfgilnpqsuvxDFhNJ", "LPI",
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
FIND_OK = {"-H", "-L", "-P", "-name", "-iname", "-path", "-ipath", "-wholename", "-regex", "-iregex", "-type",
           "-maxdepth", "-mindepth", "-newer", "-mtime", "-mmin", "-atime", "-ctime", "-size", "-perm", "-user",
           "-group", "-empty", "-print", "-print0", "-not", "-and", "-or", "-a", "-o", "-prune", "-follow",
           "-readable", "-executable", "-samefile", "-lname", "-xtype", "-depth", "-mount", "-xdev"}


def _split(command: str) -> list[list[str]] | None:
    """Words of each `|` / `&&` part, or None when a character is outside the allow list."""
    parts: list[list[str]] = []
    words: list[str] = []
    cur: str | None = None  # the word being read; None between words
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        i += 1
        if quote:
            if c == quote:
                quote = ""
            elif not (c == "\t" or " " <= c < "\x7f") or c in QUOTE_BAD:
                return None
            else:
                cur = (cur or "") + c
        elif c in "'\"":
            quote = c
            cur = cur or ""
        elif c in " \t" or c in "|&":
            if cur is not None:
                words.append(cur)
                cur = None
            if c in "|&":
                nxt = command[i] if i < n else ""
                if c == "|" and nxt in ("|", "&") or c == "&" and (nxt != "&" or command[i + 1:i + 2] in ("&", "|")):
                    return None
                i += c == "&"
                if not words:
                    return None
                parts.append(words)
                words = []
        elif c.isascii() and (c.isalnum() or c in PLAIN):
            cur = (cur or "") + c
        else:
            return None
    if quote:
        return None
    if cur is not None:
        words.append(cur)
    if not words:
        return None
    return [*parts, words]


def _path_bad(w: str) -> bool:
    """Absolute, `~` or a `..` segment, also behind `=`, `:` or `,` and glued to a short option."""
    if w.startswith("-") and not w.startswith("--"):
        return "/" in w or "~" in w or ".." in w
    return any(p.startswith(("/", "~")) or ".." in p.split("/") for p in re.split("[=:,]", w))


def _segment_ok(words: list[str]) -> bool:
    cmd, args = words[0], words[1:]
    if cmd in KEYWORDS or "=" in cmd or "/" in cmd or any(_path_bad(w) for w in args):
        return False
    if cmd == "cd":  # one relative path: no HOME, no `-`, no option
        return len(args) == 1 and not args[0].startswith("-")
    if cmd == "git":  # no option before the subcommand (-c, -C, --exec-path ...)
        return bool(args) and args[0] in GIT_READ and _options_ok("git", args[1:])
    return cmd in READ_COMMANDS and _options_ok(cmd, args)


def _options_ok(cmd: str, args: list[str]) -> bool:
    """Every option must be on the command's list; `uniq` may have one operand (a second one is its output file)."""
    cmd = {"egrep": "grep", "fgrep": "grep"}.get(cmd, cmd)
    if cmd not in OPTIONS:  # echo, true, pwd: no option that does more than print
        return True
    if cmd == "find":
        return all(w in FIND_OK for w in args if w.startswith("-") and len(w) > 1)
    flags, values, longs, numeric = OPTIONS[cmd]
    names = set(longs.split())
    glue = cmd != "tree"  # tree reads a value from the next word and then goes on with the letters of this one
    operands = 0
    skip = False  # the next word is the value of the last option
    for k, w in enumerate(args):
        if w == "--":
            operands += len(args) - k - 1
            break
        if w == "-" or not w.startswith("-"):
            if skip:
                skip = False
            else:
                operands += 1
        elif w.startswith("--"):
            if w[2:].partition("=")[0] not in names:
                return False
        elif not (numeric and w[1:].isdigit()):
            for j, ch in enumerate(w[1:], 1):
                if ch in values:  # the rest of the word is the option's value, or the next word is
                    if w[j + 1:]:
                        if not glue:
                            return False
                    else:
                        skip = True
                    break
                if ch not in flags:
                    return False
    return operands <= 1 if cmd == "uniq" else True


def read_only_bash(command: str) -> bool:
    """True when every part of the command only reads."""
    try:
        parts = _split(command)
        return parts is not None and all(_segment_ok(p) for p in parts)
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
