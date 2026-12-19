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
  denies, for a command this guard does not accept, `cd`, `pushd`, `popd` and `chdir` (`uses_cd`) and any
  command with `$`, a backtick, `{`, a backslash, a quote joined to a word, `*`, `?` or `[` (quoted or not), a
  `(` glued to a word, `trap` by name, or `.`, `source` or `eval` as a command word, also after quotes and
  backslashes are removed (`build_classes`), and logs the shape of the
  denied command (first word up to 32 characters, classes, length) as an audit row.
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

import os
import re
from html.parser import HTMLParser

READ_COMMANDS = {"cat", "ls", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "echo", "pwd",
                 "sort", "uniq", "diff", "stat", "file", "tree", "basename", "dirname", "true", "nl", "cut", "tr"}
GIT_READ = {"log", "show", "diff", "status", "ls-files", "blame", "rev-parse"}
KEYWORDS = {"for", "while", "until", "if", "elif", "else", "fi", "case", "esac", "select", "function", "do", "done",
            "then", "time", "coproc", "eval", "exec", "source", ".", "export", "declare", "typeset", "local",
            "readonly", "set", "unset", "alias", "command", "builtin", "trap", "{", "}", "!", "[[", "in"}
MAX_COMMAND = 8192
MAX_WORDS = 256
MAX_COMPONENTS = 64
MAX_PATHS = 512  # candidate paths per command
MAX_LINKS = 40  # symlink expansions per path, like ELOOP
MAX_STEPS = 4096  # path components walked per command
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
    """Words of each `|` / `&&` part and the joiner after each part, or None when a character is not allowed."""
    parts: list[list[str]] = []
    seps: list[str] = []
    words: list[str] = []
    cur: list[str] | None = None  # the characters of the word being read; None between words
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
                cur = cur if cur is not None else []  # always set when the quote opened
                cur.append(c)
        elif c in "'\"":
            quote = c
            if cur is None:
                cur = []
        elif c in " \t" or c in "|&":
            if cur is not None:
                words.append("".join(cur))
                cur = None
            if c in "|&":
                nxt = command[i] if i < n else ""
                if c == "|" and nxt in ("|", "&") or c == "&" and (nxt != "&" or command[i + 1:i + 2] in ("&", "|")):
                    return None
                i += c == "&"
                if not words:
                    return None
                parts.append(words)
                seps.append("|" if c == "|" else "&&")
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
    """A `*`, `?` or `[` anywhere, quoted or not (a pathname glob: `c?` can name `cd`, and `bash -c 'c? ..'` or
    `trap 'c? ..' DEBUG` runs quoted text as code), or an unquoted `(` glued to a word character or to `@ + !`
    (zsh `c(d|x)`, bash extglob `@(cd)`). Only used on a command the guard has already rejected."""
    prev = ""
    for ch, quoted in _chars(command):
        if ch in "*?[" or not quoted and ch == "(" and (prev.isalnum() or prev in "_@+!"):
            return True
        prev = "x" if quoted else ch
    return False


SOURCE_WORDS = {".", "source", "eval"}
BEFORE_COMMAND = {"builtin", "command", "exec", "time", "nohup", "env", "then", "do", "else", "elif", "if", "while",
                  "until", "!"}


def _command_words(command: str, joined: bool) -> list[list[str]]:
    """The words of each part of the command. A quote starts a new part too: `sh -c '. /dev/stdin'` and
    `trap 'eval c?' EXIT` run the quoted text as code. With `joined`, a quote with a word character or another
    quote right outside it glues its neighbours instead (`"so'u'rce x"`, `'ev'"al"`) and a backslash is deleted."""
    parts: list[list[str]] = [[]]
    cur: list[str] = []
    n = len(command)
    for i, ch in enumerate(command):
        if joined and ch == "\\":
            continue
        if ch in " \t;|&(){}<>`$\n\r'\"":
            glued = ch in "'\"" and joined and bool(cur) and i + 1 < n and (command[i + 1].isalnum()
                                                                           or command[i + 1] in "_'\"")
            if glued:
                continue
            if cur:
                parts[-1].append("".join(cur))
                cur = []
            if ch not in " \t":
                parts.append([])
        else:
            cur.append(ch)
    if cur:
        parts[-1].append("".join(cur))
    return parts


def _runs_source(command: str) -> bool:
    """`.`, `source` or `eval` as the command word of any part: after `; | & ( ) { } < >`, a backtick, `$`, a newline,
    a quote or a word such as `builtin`. They run text built at run time (`. <(printf 'c%s ..' d)`). The check runs
    twice, on the words as written and on the words with joined quotes and backslashes removed (`bash -c "e'v'al x"`)."""
    for joined in (False, True):
        for words in _command_words(command, joined):
            i = 0
            while i < len(words) and (words[i] in BEFORE_COMMAND or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", words[i])):
                i += 1
            if i < len(words) and words[i] in SOURCE_WORDS:
                return True
    return False


def _runs_trap(command: str) -> bool:
    """`trap` as a word once quotes and backslashes are removed (`t'r'ap`, `"trap"`). It is the only way quoted text
    runs as code in the agent's own shell (`trap 'cd ..' DEBUG`), so a read-only role never uses it."""
    text = re.sub(r"[\"'\\{},]", "", command)
    return "trap" in re.split(r"[^A-Za-z0-9_./]+", text)


def build_classes(command: str) -> list[str]:
    """Which ways a command can build a word out of pieces: `$`, a backtick, `{`, `\\`, a quote joined to a word,
    a glob character (`*`, `?`, `[`, quoted or not) and `.`, `source` or `eval` in command position, also after quotes
    and backslashes are removed, and `trap` by name. Such a command that `read_only_bash` does not accept is denied
    in a read-only role, never asked."""
    bare = re.sub(r"[\"'\\]", "", command)
    found = [("dollar", "$" in command), ("backtick", "`" in command), ("brace", "{" in command),
             ("backslash", "\\" in command), ("quote-join", _quote_joined(command)),
             ("glob", _has_glob(command) or _has_glob(bare)), ("source", _runs_source(command)),
             ("trap", _runs_trap(command))]
    return [name for name, hit in found if hit]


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
