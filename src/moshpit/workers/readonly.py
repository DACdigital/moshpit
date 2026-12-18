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
FIND_WRITES = {"-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
SEPARATORS = {"&&", "||", ";", "|", "\n"}
GIT_RUNS = ("--output", "--ext-diff", "--textconv", "--exec-path")  # write a file, or run a configured program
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
    if cmd == "git":
        sub = next((w for w in args if not w.startswith("-")), "")
        return sub in GIT_READ and not any(w.startswith(GIT_RUNS) for w in args)
    if cmd not in READ_COMMANDS:
        return False
    if cmd == "find":
        return not FIND_WRITES & set(args)
    if cmd == "uniq":  # a second file argument is the output file
        return sum(not w.startswith("-") for w in args) <= 1
    if cmd == "file":
        return not any(w == "-C" or _long(w, "--compile") for w in args)
    if cmd in ("sort", "tree"):  # -o FILE, also inside a cluster such as -ro
        if any(_short_has(w, "o") or _long(w, "--output") for w in args):
            return False
        return cmd == "tree" or not any(_long(w, "--compress-program") for w in args)
    if cmd == "rg":  # --pre and --hostname-bin run a program
        return not any(w.split("=")[0] in ("--pre", "--hostname-bin") for w in args)
    return True


def _short_has(word: str, letter: str) -> bool:
    return word.startswith("-") and not word.startswith("--") and letter in word


def _long(word: str, option: str) -> bool:
    """True for the option or any abbreviation getopt would accept, with or without =VALUE."""
    name = word.split("=")[0]
    return len(name) > 2 and name.startswith("--") and option.startswith(name)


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
