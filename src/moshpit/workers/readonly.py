"""Bash commands that only read.

A planner waited 55 minutes on a gate for `cd specs && for f in ...; do cat $f.md; done`. Commands like that go
through without a gate. This check is deliberately narrow: listed read commands only, no redirection, no command
substitution, no variable assignment. Which paths may be read is not decided here: the deny-read hook and the
Bash sandbox still hold every command to the project.
"""

import shlex
from html.parser import HTMLParser

READ_COMMANDS = {"cat", "ls", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "echo", "pwd", "cd",
                 "sort", "uniq", "diff", "stat", "file", "tree", "basename", "dirname", "true", "nl", "cut", "tr"}
GIT_READ = {"log", "show", "diff", "status", "ls-files", "blame", "rev-parse"}
SEPARATORS = {"&&", "||", ";", "|", "\n"}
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
LOOP_WORDS = {"done", "fi"}


def _segment_ok(words: list[str]) -> bool:
    if not words:
        return True
    if words[0] in ("do", "then"):
        return _segment_ok(words[1:])
    if words[0] in LOOP_WORDS and len(words) == 1:
        return True
    if words[0] == "for":  # for NAME in WORDS ; the body comes after "do"
        return len(words) >= 3 and words[1].isidentifier() and words[2] == "in"
    cmd = words[0]
    if "=" in cmd or "/" in cmd:  # VAR=value cmd, or a path to some program
        return False
    args = words[1:]
    if cmd == "git":  # no option before the subcommand (-c, -C, --exec-path ...)
        if not args or args[0] not in GIT_READ:
            return False
        return _options_ok("git", args[1:])
    if cmd not in READ_COMMANDS:
        return False
    if cmd == "uniq" and sum(not w.startswith("-") for w in args) > 1:  # a second file is the output file
        return False
    return _options_ok(cmd, args)


def _options_ok(cmd: str, args: list[str]) -> bool:
    """Every option must be on the command's list. Words that are not options (files, patterns) pass."""
    cmd = {"egrep": "grep", "fgrep": "grep"}.get(cmd, cmd)
    if cmd not in OPTIONS:  # echo, true, pwd, cd: no option that does more than print
        return True
    if cmd == "find":
        return all(w in FIND_OK for w in args if w.startswith("-") and len(w) > 1)
    flags, values, longs, numeric = OPTIONS[cmd]
    for w in args:
        if w == "--":
            break
        if w == "-" or not w.startswith("-"):
            continue
        if w.startswith("--"):
            if w[2:].split("=")[0] not in longs.split():
                return False
        elif not (numeric and w[1:].isdigit()):
            for ch in w[1:]:
                if ch in values:  # the rest of the word is the option's value
                    break
                if ch not in flags:
                    return False
    return True


def read_only_bash(command: str) -> bool:
    """True when every part of the command only reads."""
    if not command or any(c in command for c in ("`", "$(", "<(", ">(", ">", "<")):
        return False
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        lex.whitespace = " \t"  # as in bash: not \r or other characters
        lex.commenters = ""  # shlex would drop everything after a "#", even a line the shell still runs
        tokens = list(lex)
    except ValueError:
        return False
    words: list[str] = []
    for t in tokens + [";"]:
        if t in SEPARATORS:
            if not _segment_ok(words):
                return False
            words = []
        elif set(t) <= set(";&|"):  # "&" (background) or another operator
            return False
        else:
            words.append(t)
    return True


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
