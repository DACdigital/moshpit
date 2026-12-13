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
    if cmd == "git":
        sub = next((w for w in words[1:] if not w.startswith("-")), "")
        return sub in GIT_READ and "--output" not in " ".join(words)
    if cmd not in READ_COMMANDS:
        return False
    if cmd == "find" and FIND_WRITES & set(words):
        return False
    if cmd == "sort" and any(w == "-o" or w.startswith("--output") for w in words):
        return False
    return True


def read_only_bash(command: str) -> bool:
    """True when every part of the command only reads."""
    if not command or any(c in command for c in ("`", "$(", "<(", ">(", ">", "<")):
        return False
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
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
