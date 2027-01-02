"""Keep the person behind moshpit out of project repos.

A project repo is shared. The OS user name, an email, a personal name or a home path must not reach it.
"""

import getpass
import logging
import os
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path

log = logging.getLogger(__name__)

_NAME_SUFFIX = ("Error", "Exception", "Warning", "Exit")
# Built-in exception classes whose names do not end in a suffix above. An explicit table, so no name is looked up
# by string in the builtins module.
BUILTIN_EXCEPTIONS: dict[str, type[BaseException]] = {
    "KeyboardInterrupt": KeyboardInterrupt,
    "StopIteration": StopIteration,
    "StopAsyncIteration": StopAsyncIteration,
    "ExceptionGroup": ExceptionGroup,
    "BaseExceptionGroup": BaseExceptionGroup,
}
_LEAD = re.compile(r"([A-Za-z_][A-Za-z0-9_.]{0,39}): ")


def _exception_name(name: str) -> bool:
    """True for a name that looks like an exception type: at most 40 characters, ending in Error, Exception,
    Warning or Exit, or a built-in exception such as `KeyboardInterrupt`."""
    last = name.rsplit(".", 1)[-1]
    return name.endswith(_NAME_SUFFIX) or last in BUILTIN_EXCEPTIONS


_PATH_START = r"(?:file://)?(?:~[\w.-]*)?/"  # an absolute path, a home path or a file URL
# A quoted path ends at its own quote; a quote inside a word (Bob's) does not end it.
_QUOTED_PATH = re.compile(rf"(?<!\w)([\"'`]){_PATH_START}.*?\1(?!\w)")
# An unquoted path may hold spaces, so it runs to a clear end: ": ", "; ", a quote, the next path or the line end.
# Words after a path are lost with it: better than leaving the rest of a folder or file name. "://" is a URL, not a path.
_BARE_PATH = re.compile(
    rf"(?:(?<![\w./\\~<>-])|(?<=\s-[A-Za-z]))(?!(?<=:)//){_PATH_START}(?=\S).*?"  # also glued to a flag, -I/x
    rf"(?=:(?:\s|$)|;\s|[ \t][\"'`]|[\"'`](?!\w)|$"
    rf"|(?<![ \t])(?:(?:[ \t](?:and|or|to|->))?[ \t]+{_PATH_START}\S|[ \t]+$))", re.M)  # once per run of spaces: linear
_YAML_QUOTE = re.compile(r"\n[ \t]+[^\n]*\n[ \t]*\^")  # the lines of the file a YAML error prints, with their mark
_GIT_OUTPUT = re.compile(r"\bgit ([\w-]+)((?: [\w-]+)?)[^\n]{0,4096}? failed:(?s:.*)")  # 4096: the longest path
_SETUP_OUTPUT = re.compile(r"(setup command failed \(-?\d+[^)\n]*\)):(?s:.*)")


def hide_paths(text: str) -> str:
    """Every absolute path and home path as <path>, also one with spaces. Relative paths stay."""
    return _BARE_PATH.sub("<path>", _QUOTED_PATH.sub(r"\1<path>\1", text))


def cut_file_quotes(text: str) -> str:
    """Without the lines of the file that a YAML error quotes."""
    return _YAML_QUOTE.sub("", _cap(text))


# The fixed starts of keys, once for the cleaners here, `key_kinds` and `secret_line`. Each also ends normal words (task-,
# highs_, disk_live_, wxapp-). So no letter or digit may stand before one, except the last one of an escape: \n, \x0a,
# \u000a, \303 or %20.
_EDGE = (r"(?:(?<![A-Za-z0-9])|(?<=\\[abfnrtv0])|(?<=\\[0-7]{3})|(?<=\\x[0-9A-Fa-f]{2})|(?<=\\u[0-9A-Fa-f]{4})"
         r"|(?<=%[0-9A-Fa-f]{2}))")
_GITHUB, _GITLAB, _SLACK = r"(?:ghp_|gho_|ghu_|ghs_|ghr_|github_pat_)", r"(?:glpat|gldt|glrt)-", r"(?:xox[a-z]?|xapp)-"
_API, _STRIPE = "sk-", r"(?:sk|rk)_live_"
_FORGE = rf"{_EDGE}(?:{_GITHUB}|{_GITLAB}|{_SLACK})"
_AWS, _GOOGLE = r"(?:AKIA|ASIA)[0-9A-Z]{16}\b", r"AIza[\w-]{30,}"
_PEM_MARK = r"[A-Z ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
# Key shapes. `sk-` needs 8+ token characters, so `sk-learn` stays. Prefixes in any case.
_TOKEN = re.compile(rf"(?:{_EDGE}{_API}[\w-]{{8,}}|{_FORGE}[\w-]*)", re.IGNORECASE)
_LONG_TOKEN = re.compile(r"(?<![\w-])[A-Za-z0-9_-]{20,}(?![\w-])")  # any long run, also before ": "
# A whole URL, read once. Its query is cut: a key of a package index or a remote sits there.
_URL = re.compile(r"\b\w+://[^\s\"'`<>]*")
# The start of a new line of an installer's report. Any other line continues the one before it.
_NEW_ITEM = re.compile(r"(?:├─▶|╰─▶|caused by:|hint:|warning:|\[stderr\]|error:|×)", re.IGNORECASE)


def _unwrap(text: str) -> str:
    """Undo the line wrap of an installer's report, which splits a path with spaces."""
    lines: list[list[str]] = []  # the parts of each line, joined once: linear
    new = True
    for line in text.splitlines():
        line = line.strip().removeprefix("│").strip()
        if new or not line or _NEW_ITEM.match(line):
            lines.append([line])
        else:
            lines[-1].append(line)
        new = not line
    return "\n".join(" ".join(parts) for parts in lines)


# The secrets a repo file can hold beside the key shapes above. Each pattern starts once per word or literal and never
# rescans, so large input stays linear.
# A value runs to the next space, whatever it holds; a quoted one also takes what is glued to its end. Hiding a few
# characters too many is fine, showing the rest of a password is not.
_VALUE = r"""(?:(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`[^`\n]*`)\S*|\S+)"""
# A name that ends in one of these words, also in camelCase: clientSecret, DB_PASS, signing_key.
_SECRET_WORD = (r"[\w-]*(?:token|secret|password|passwd|passphrase|pwd|apikey|secretkey|accesskey|privatekey"
                r"|authorization|[_-]key|[_-]pass|(?-i:[a-z]Key))")
# What a listed name gives away is the rest of its line: no form of value is modelled. With nothing there but YAML block
# marks, the next line that is not empty goes too.
_REST = r"(?:[ \t\r]*(?:[|>][-+0-9|>]*[ \t\r]*)?\n(?:[ \t\r]*\n)*)?[^\n]+"
# NAME=value. In a Markdown code span (`NAME=value`) the closing backtick ends the value, and `NAME=` has none: else
# the backtick opens a "quoted value" and the words up to the next one are lost. The span ends only at a backtick with
# nothing but punctuation before the next space. A value with a quote or a backslash is read as outside a span.
_SPAN_END = r"`[.,;:!?)\]}*]*(?!\S)"
_ENV = re.compile(rf"""((?<!`)`)?(?<!\w)([A-Z][A-Z0-9_]+=)"""
                  rf"""(?(1)(?:(?={_SPAN_END})|[^`\s"'\\]+(?={_SPAN_END})|{_VALUE})|{_VALUE})""")


def _hide_env_value(m: re.Match[str]) -> str:
    return f"{m[1] or ''}{m[2]}{'<secret>' if m.end() > m.end(2) else ''}"


_PEM = re.compile(rf"-----BEGIN {_PEM_MARK}(?s:.*?)(?:-----END {_PEM_MARK}|\Z)")
_CLOUD_KEY = re.compile(rf"{_EDGE}(?:{_AWS}|{_GOOGLE}|{_STRIPE}[\w-]{{8,}})")
_JWT = re.compile(r"(?<![\w-])eyJ[\w-]+\.[\w-]+\.[\w-]+")
_CONFIG_SECRETS = (
    (_PEM, "<secret>"),
    (re.compile(r"\bBearer[ \t]+[\w.~+/=-]{8,}", re.IGNORECASE), "Bearer <secret>"),
    (_CLOUD_KEY, "<secret>"),
    (_JWT, "<secret>"),
    (_ENV, _hide_env_value),
    (re.compile(rf"""(?<![\w-])({_SECRET_WORD}[*_`"']{{0,4}}[ \t]*[:=][ \t]*){_REST}""", re.IGNORECASE),
     r"\1<secret>"),
    (re.compile(rf"(?<![\w-])(--(?:password|passwd|passphrase|pwd|token|secret|api[_-]?key)[ \t]+){_VALUE}",
                re.IGNORECASE), r"\1<secret>"),
    # a long run of letters and digits with no separator; names with - or _ stay readable
    (re.compile(r"(?<![A-Za-z0-9+])(?=[A-Za-z+]*\d)(?=[0-9+]*[A-Za-z])[A-Za-z0-9+]{32,}"), "<secret>"),
)
# What is a whole key, not only the start of one: a cleaner may hide too much, a check that refuses may not. Each length
# is below that of a real key. Every pattern takes the rest of its word, so none reads a character twice: linear.
_KEY_KINDS = tuple((kind, re.compile(shape)) for kind, shape in (
    ("private key", rf"-----BEGIN {_PEM_MARK}"),
    ("GitHub token", rf"{_EDGE}{_GITHUB}\w{{30,}}"),
    ("GitLab token", rf"{_EDGE}{_GITLAB}[\w-]{{20,}}"),
    ("Slack token", rf"{_EDGE}{_SLACK}[\w-]{{30,}}"),
    ("AWS access key", _EDGE + _AWS),
    ("Google API key", _EDGE + _GOOGLE),
    ("Stripe live key", rf"{_EDGE}{_STRIPE}\w{{20,}}"),
))
_API_WORD = re.compile(rf"{_EDGE}{_API}([\w-]{{20,}})")
_API_RUN = re.compile(r"\w{20}")  # without a dash: `sk-loading-spinner-container-wide` is a name
# Whether a text has the start of a key at all: fast, so ordinary lines cost nothing.
_ANY_KEY = re.compile("|".join(("-----BEGIN ", _GITHUB, _GITLAB, _SLACK, _API, _STRIPE, _AWS, _GOOGLE)))


def key_starts(text: str) -> list[int]:
    """Where the start of a key stands in a text, also inside a word, so also where no key is."""
    return [m.start() for m in _ANY_KEY.finditer(text)]


def _whole_keys(text: str) -> list[tuple[str, int]]:
    """The kind of each whole key in a text, and where the first one of that kind starts."""
    if not _ANY_KEY.search(text):
        return []
    found = [(kind, m.start()) for kind, shape in _KEY_KINDS if (m := shape.search(text))]
    api = next((word for word in _API_WORD.finditer(text) if _API_RUN.search(word[1])), None)
    return [*found, ("API key (sk-)", api.start())] if api else found


def key_kinds(text: str) -> list[str]:
    """The kinds of the whole keys in a text, by their fixed shapes. Never the matched text."""
    return [kind for kind, _ in _whole_keys(text)]


_WORD = re.compile(r"\S+")
# A home folder, wherever it stands: also glued to markdown marks or a shell redirect.
_HOME_DIR = re.compile(r"""/(?:home|Users)/[^/\s"'`<>:;,]+""")


def _hide_login(word: re.Match[str]) -> str:
    """The login of a URL runs to the last @ of the word, so a password with @ or / is hidden whole. No regex: linear."""
    head, mark, rest = word[0].partition("://")
    return f"{head}{mark}<secret>@{rest.rpartition('@')[2]}" if "@" in rest else word[0]


def _hide_config_secrets(text: str) -> str:
    home = str(Path.home()).rstrip("/")
    if home:
        text = text.replace(home, "~")
    text = _WORD.sub(_hide_login, _HOME_DIR.sub("~", text))
    for pattern, shown in _CONFIG_SECRETS:
        text = pattern.sub(shown, text)
    return text


# What `secret_line` finds beside every whole key of `key_kinds`. Here a shorter key counts too when it has a digit, so a
# word such as `sk-learn-extra`, a bare prefix (`ghp_`) and "Bearer authentication" are none. The look-ahead is bounded:
# linear. A login is `user:password@` before the first slash of a URL. A placeholder (/home/$USER) names nobody.
_REAL_SECRETS = (
    _CLOUD_KEY, _JWT,
    re.compile(rf"(?:{_EDGE}{_API}|{_FORGE})(?=[\w-]{{0,200}}\d)[\w-]{{16,}}", re.IGNORECASE),
    re.compile(r"\bBearer[ \t]+(?=[\w.~+/=-]{0,200}\d)[\w.~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"://[^\s/@:]*:[^\s/]+@"),
    re.compile(rf"(?<![A-Za-z0-9])(?!/\w+/[$*{{~]){_HOME_DIR.pattern}"),
)


def secret_line(text: str) -> int | None:
    """The number of the first line that holds a key, a private key, a login in a URL or a home folder, or None. For a
    refusal: a key the push and merge scans stop on must not get into a commit. `safe_text` is for a display: it hides
    far more (every path, NAME=value, "password: ..."), and most of that is ordinary text."""
    found = [start for _, start in _whole_keys(text)] + [m.start() for p in _REAL_SECRETS if (m := p.search(text))]
    home = str(Path.home()).rstrip("/")
    if home and (m := re.search(rf"(?<![A-Za-z0-9]){re.escape(home)}(?![\w-])", text)):
        found.append(m.start())
    return text.count("\n", 0, min(found)) + 1 if found else None


# For a person who must read a change: a line that gives a secret away is left out whole, and the reader is told. So the
# shapes are narrower than _CONFIG_SECRETS: a command after `TOKEN=x;` stays, and so does a reference such as ${TOKEN}.
_REFERENCE = r"""(?!\\?["'`]?(?:(?:basic|bearer|token)[ \t]+)?(?:\$\{\w+\}|\$(?-i:[A-Z_][A-Z0-9_]*))(?:[\s"'`\\,;\])}]|$))"""
_NAMED = rf"""(?<![\w-]){_SECRET_WORD}[*_`"'\\]{{0,4}}[ \t]*[:=]"""
_FLAG = r"""(?<![\w-])--(?:password|passwd|passphrase|pwd|token|secret|api[_-]?key)"""
# a value without quotes: one word, up to the end of the line, a quote, a comma, a closing bracket or a comment
_BARE = r"""(?!\$\([^()]*\))[^\s"'`\\|>][^\s"'`,\])}]*(?:[ \t\r]*$|["'`,\])}]|[ \t]+\#)"""
_GIVEN_AWAY = re.compile(
    rf"""{_NAMED}[ \t]*{_REFERENCE}(?:\\?(["'`])(?!\\?\1)|(?:basic|bearer|token)[ \t]+\S|{_BARE})"""
    rf"""|{_FLAG}["']?(?:[ \t]*[,=]|[ \t])[ \t]*{_REFERENCE}["']?[^\s"']"""
    r"""|(?-i:^[\s"'#>|]*(?=[a-z0-9+/]*[A-Z])(?=[A-Z0-9+/]*[a-z])(?=[A-Za-z+/]*\d)[A-Za-z0-9+/]{40,}={0,2}(?:\\n)?[\s"',]*$)""",
    re.IGNORECASE)
_NEXT_LINE = re.compile(rf"""(?:{_NAMED}[ \t]*[|>]?[-+0-9]{{0,2}}|{_FLAG}["']?,?)[ \t\r]*$""", re.IGNORECASE)
# a YAML block under a secret name: its value is in the lines below
_BLOCK = re.compile(rf"""{_NAMED}[ \t]*[|>][-+0-9]{{0,2}}(?:[ \t]+\#.*)?[ \t\r]*$""", re.IGNORECASE)


def gives_secret_away(line: str, before: str = "") -> bool:
    """True for a line that holds a key, a login, a home folder, a named password, or only a part of a key. `before` is
    the line above it, which can hold the name."""
    return bool(secret_line(line) or _GIVEN_AWAY.search(line) or _NEXT_LINE.search(before[-200:]))


def secret_block_lines(text: str) -> set[int]:
    """The numbers of the lines of each private key, from its first line to its last, and of each YAML block under a
    secret name: the lines after it that are empty or further in than the name."""
    out: set[int] = set()
    line, at = 1, 0
    for m in _PEM.finditer(text):
        first = line + text.count("\n", at, m.start())
        line, at = first + m[0].count("\n"), m.end()
        out.update(range(first, line + 1))
    name_at = None  # how far in the name of the block is
    for n, row in enumerate(text.split("\n"), 1):
        at = len(row) - len(row.lstrip(" "))
        if name_at is not None and (at > name_at or not row.strip()):
            out.add(n)
        else:
            name_at = at if _BLOCK.search(row[-200:]) else None
    return out


# drawn as nothing, though their category is a letter or a mark; U+FE0F (a coloured emoji) is harmless and stays
_BLANK = frozenset(map(chr, (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x2800, 0x3164, 0xFFA0,
                             *range(0xFE00, 0xFE0F), *range(0xE0100, 0xE01F0))))


def unseen(c: str) -> bool:
    """A character that a person cannot see on a screen, or that changes the order of the others. A tab is none."""
    return c in _BLANK or (c != "\t" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))


TEXT_CAP = 20_000  # characters of one input the cleaners take


def _cap(text: str, size: int = TEXT_CAP, *, last: bool = False) -> str:
    """The start of a long text (`last`: its end), cut before any pattern runs: the cost of some grows with the
    square of the input. No trailing spaces are left at the cut."""
    if len(text) <= size:
        return text
    return text[-size:] if last else text[:size].rstrip()


def cut_queries(text: str) -> str:
    """Every full URL (with `://`) without its query. A route without a host keeps its text."""
    return _URL.sub(lambda url: url[0].partition("?")[0], text)


def safe_text(text: str, *, last: int | None = None, wrapped: bool = False, long_tokens: bool = False,
              secrets: bool = False) -> str:
    """Process output or exception text for an agent or an audit row. The order is fixed: unwrap, hide tokens and
    URL queries, hide paths, and only then cut, so no cut or line break leaves a piece of a path or a key.
    `last` keeps the last that many characters. `long_tokens` also hides any long run: for command output, not for text that names files and tools.
    `secrets` also hides what a project file can hold: env and password values, URL logins, private keys, more key
    shapes and any home folder. Only TEXT_CAP characters of the input are cleaned and kept."""
    text = _cap(text, last=bool(last))
    if wrapped:
        text = _unwrap(text)
    if secrets:
        text = _hide_config_secrets(text)
    text = _TOKEN.sub("<secret>", cut_queries(text))
    if long_tokens:
        text = _LONG_TOKEN.sub("<secret>", text)
    text = hide_paths(scrub_paths(text))
    return text[-last:] if last else text


def hide_secrets(text: str) -> str:
    """Keys, passwords, logins and home folders hidden, for text of an app: its paths and addresses stay."""
    return _TOKEN.sub("<secret>", _hide_config_secrets(_cap(text)))


def error_block(text: str) -> str:
    """What a failed installer says went wrong: from its first `error:` or `×` line on, on one line, at most 300
    characters. With no such line, the last line."""
    lines = text.strip().splitlines() or [""]
    start = next((i for i, line in enumerate(lines) if line.strip().startswith(("error:", "×"))), len(lines) - 1)
    block = safe_text("\n".join(lines[start:]), wrapped=True, long_tokens=True)
    return " ".join(block.split())[:300]


def _cut_output(text: str) -> str:
    """A failed git or setup command keeps its name, not what it printed."""
    return _SETUP_OUTPUT.sub(r"\1", _GIT_OUTPUT.sub(r"git \1\2 failed", text))


def agent_text(text: str) -> str:
    """Error text that an agent may read: no git or setup output, no quoted file lines, no absolute or home path.
    Relative paths and the other lines stay: the agent needs them to act."""
    return safe_text(cut_file_quotes(_cut_output(_cap(text))))


def agent_error(e: BaseException) -> str:
    """`agent_text` of an exception. An OS error gives its reason only, never the file name."""
    return agent_text((isinstance(e, OSError) and e.strerror) or str(e))


def short_reason(text: str) -> str:
    """A failure reason for a task's history or a run event: the first line, no paths, no key-like tokens, at most
    200 characters. Only a leading exception name is spared."""
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    lead = _LEAD.match(line)
    head, line = (lead.group(0), line[lead.end():]) if lead and _exception_name(lead.group(1)) else ("", line)
    line = safe_text(_cut_output(_cap(line, 2_000)), long_tokens=True)  # 200 are kept
    return (head + re.sub(r"\S*/\S*", "<path>", line))[:200]  # every path, also a relative one


NEUTRAL = "po"
_warned: set[str] = set()


def os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no user entry for this uid
        return ""


def is_personal(value: str | None) -> bool:
    """True for an empty value, the OS user name, an email, or anything with a space (a personal name)."""
    v = (value or "").strip()
    if not v or "@" in v or any(c.isspace() for c in v):
        return True
    return v.lower() == os_user().lower()


NEUTRAL_GIT = ["-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost"]


def git_identity_args(local_name: str | None, local_email: str | None) -> list[str]:
    """Git `-c` args for a moshpit commit. A neutral identity set in the repo itself is kept; anything else
    (none set, so git would use the global user, or a personal one) is replaced by the neutral identity."""
    email = (local_email or "").strip().lower()
    # Only addresses that reach no person: a noreply address of a forge can carry a personal handle.
    neutral_email = email.endswith(".invalid") or email.endswith("@localhost")
    if is_personal(local_name) or not neutral_email:
        return list(NEUTRAL_GIT)
    return []


GIT_IDENTITY_ENV = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL")


FORGE_ENV_PREFIX = "MOSHPIT_FORGE_"


def forge_free_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment (the process one by default) without any MOSHPIT_FORGE_* variable. The forge
    tokens are for moshpit only: every child that runs project or agent-written code gets this env."""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if not k.startswith(FORGE_ENV_PREFIX)}


BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM")
_SECRET_NAME = re.compile(r"^(SSH_AUTH_SOCK$|GIT_|GH_|GITHUB_|GITLAB_|AWS_|GOOGLE_|AZURE_|MOSHPIT_FORGE_)|(_TOKEN|_KEY)$",
                          re.ASCII)


def minimal_env(base: Mapping[str, str] | None = None, extra: tuple[str, ...] = ()) -> dict[str, str]:
    """A fixed env built from scratch for a child that runs project or agent-written code: the names of BASE_ENV and
    of `extra` that `base` (the process env by default) has, and nothing else. A name that looks like a credential
    (SSH_AUTH_SOCK, GIT_*, GH_*, GITHUB_*, GITLAB_*, AWS_*, GOOGLE_*, AZURE_*, MOSHPIT_FORGE_*, *_TOKEN, *_KEY) is
    refused in `extra`, so that a later edit cannot let one in by a name on a list."""
    for name in extra:
        if _SECRET_NAME.search(name):
            raise ValueError(f"{name} cannot be passed to a child process")
    src = os.environ if base is None else base
    return {k: src[k] for k in (*BASE_ENV, *extra) if k in src}


# The `-c` options of every git call of moshpit on a repo, before the subcommand: the repo's (and the user's) config
# cannot start a program through fsmonitor, a hook file, a signing or signature check, or a background gc. -c beats
# it. `gitsafe.no_programs` adds what depends on the repo: the hooks that only its config defines.
NO_PROGRAMS = ["-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
               "-c", "maintenance.auto=false", "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false",
               "-c", "log.showSignature=false", "-c", "merge.verifySignatures=false", "-c", "gpg.program=/bin/false",
               "-c", "gpg.ssh.program=/bin/false", "-c", "gpg.x509.program=/bin/false",
               "-c", "diff.submodule=short",  # git would diff inside a submodule with a second git, without PLAIN_DIFF
               # Keeps git out of submodules: no second git in one, and no merge or checkout changes its files. A
               # per-name `ignore` beats the first one: `gitsafe.no_programs` gives each of those the same value.
               "-c", "diff.ignoreSubmodules=dirty", "-c", "submodule.recurse=false"]
# The git subcommands that print a diff, and the flags that keep a program of the config out of it.
DIFF_LIKE = frozenset({"diff", "log", "show", "diff-tree", "diff-index", "diff-files", "format-patch", "whatchanged"})
PLAIN_DIFF = ("--no-ext-diff", "--no-textconv")


# Variables that point git at another repository, index or object store. moshpit started with one of them (from a hook,
# say) would otherwise work there. A call that needs one sets it itself, after `git_env`.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")

# In every env that moshpit builds for a git call on the host: git-lfs then downloads no file and leaves the pointer.
# Set after anything inherited, so a `0` from outside does not count. The two settings beat every config file:
# - `lfs.url` is an address that reaches nothing, as some git-lfs versions connect before they read the variable;
# - `merge.lfs.driver` is git's own line merge, as the git-lfs driver downloads: two changes of one file are a conflict.
#   `|| exit 1`, as git takes the code of a binary file (255) for a failure, not a conflict.
NO_LFS_DOWNLOAD = {
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "lfs.url", "GIT_CONFIG_VALUE_0": "file:///dev/null",
    "GIT_CONFIG_KEY_1": "merge.lfs.driver", "GIT_CONFIG_VALUE_1": "git merge-file --marker-size=%L %A %O %B || exit 1",
}


def git_env(base: dict | None = None) -> dict:
    """The environment for moshpit's git calls, without identity variables: they would beat `-c user.*`.
    Forge tokens are dropped too: a git hook or filter is code of the project."""
    # GIT_CONFIG_* can set user.name or user.email too, on the path where no -c identity is passed.
    env = {k: v for k, v in forge_free_env(base).items()
           if k not in GIT_IDENTITY_ENV and k not in GIT_LOCATION_VARS and k != "GIT_CONFIG" and not k.startswith("GIT_CONFIG_")}
    # An agent that can write .git can `git replace` a commit; with this set, a commit id always means that commit.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    # A path from an agent or a user is a file name, never a pattern: `a*` must not also match `ab`, and `:(top)` or
    # `:(exclude)` in a name is part of the name. Every git call of moshpit passes a path as a plain string.
    env["GIT_LITERAL_PATHSPECS"] = "1"
    # No network: an object that a partial clone lacks is not fetched, as that starts ssh or a helper of the config's
    # choosing. Older git does not know the first name, so no protocol is allowed either (the list is empty). A call
    # that needs the network sets its own GIT_ALLOW_PROTOCOL.
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["MOSHPIT_OFF"] = "false"  # the values `gitsafe.no_programs` gives a switch with `--config-env`
    env["MOSHPIT_DIRTY"] = "dirty"
    # The global config is not read: it names programs and settings that moshpit's calls do not need. What a call on a
    # project does need of it, `gitsafe.host_env` passes on.
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env.update(NO_LFS_DOWNLOAD)
    # No ssh: a call that needs it (the push) sets its own command after this.
    env.update({"GIT_SSH_COMMAND": "/bin/false"})
    return env


def neutral_actor(value: str | None) -> str:
    """The actor id to record: `value` if it is neutral, else "po". Warns once per rejected value."""
    if not is_personal(value):
        return (value or "").strip()
    if value and value.strip() and value not in _warned:
        _warned.add(value)
        log.warning("actor %r looks personal; using %r instead", "<hidden>", NEUTRAL)
    return NEUTRAL


def scrub_paths(text: str | None) -> str:
    """Replace the user's home directory prefix with "~" (so /home/alex/x becomes ~/x)."""
    if not text:
        return text or ""
    user = os_user()
    prefixes = {str(Path.home()).rstrip("/")}
    if user:
        prefixes |= {f"/home/{user}", f"/Users/{user}"}
    for p in sorted((p for p in prefixes if len(p) > 1), key=len, reverse=True):
        # only at a path start: not after a path character, so /mnt/home/alex/x stays as it is
        text = re.sub(r"(?:(?<![\w./-])|(?<=file://))" + re.escape(p) + r"(?![\w.-])", "~", text)
    return text


def scrub_data(value):
    """scrub_paths over every string in nested dicts and lists. Do this before a YAML dump, not after:
    a bare ~ in YAML text reads back as null."""
    if isinstance(value, str):
        return scrub_paths(value)
    if isinstance(value, dict):
        return {k: scrub_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_data(v) for v in value]
    return value


def expand_home(ref: str | None) -> str:
    """Undo scrub_paths for a local ref that is about to be read: ~/x becomes the real path."""
    ref = (ref or "").strip()
    return str(Path(ref).expanduser()) if ref == "~" or ref.startswith("~/") else ref
