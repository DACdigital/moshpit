"""Post a review round on a pull request.

`Forge` is the small interface a git host must offer; `GitHub` implements it by shelling out to `gh`.
`GitLab` (integrations/gitlab.py) does the same through `glab`. The runner that calls `gh` and the host check are injected, so tests
never touch the network.

The same account cannot approve its own pull request, so the verdict is written in the review body and the
GitHub review event is always COMMENT. Review text is saved to a file when it arrives and posted from that file.
Text is scrubbed of AI attribution and home paths before it leaves. `run_tool` passes every posted text through
`neutralise`, so no comment pings a person, closes an issue or runs a quick action.
"""

import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import urllib.parse
from collections.abc import Callable
from itertools import accumulate, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from moshpit import audit, privacy, push_scan
from moshpit.flow.hygiene import ATTRIBUTION, HOME
from moshpit.integrations.config import data_dir_of
from moshpit.safe_read import read_text_safe, write_bytes_under

log = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess]

VERDICTS = {"approve": "approved", "changes": "changes requested"}


class ForgeError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status  # the HTTP status the host answered, when the error text showed one
        self.rate_limited = "rate limit" in message.lower()  # GitHub says so with a 403 too


class CredentialFound(ForgeError):
    """A text to post has a credential. The message names its kind, never the value."""

    def __init__(self, kind: str):
        super().__init__(f"the text has a credential ({kind})")
        self.kind = kind


class Stopped(Exception):
    """A person's stop holds: no call was made. Not a ForgeError, so that no host code goes on without the answer."""


_STATUS_TEXT = re.compile(r"\bHTTP[ /]?(?:\d(?:\.\d)? )?([1-5]\d\d)\b", re.I)  # "(HTTP 422)", "HTTP 400 Bad Request"
_STATUS_LEAD = re.compile(r"^\s*(?:\w+: )?([1-5]\d\d)\b")  # "glab: 422 Unprocessable Entity", "400 Bad request - ..."


def http_status(text: str | None) -> int | None:
    """The HTTP status in what `gh` or `glab` printed, or None when no known shape shows one. Known shapes: `HTTP 422`
    or `(HTTP 422)` anywhere; a first line that starts with the status (`glab: 422 Unprocessable Entity`); a JSON body
    whose `status` is a number or whose `message` starts with the status. A bare number somewhere in the text is not a
    status."""
    s = (text or "").strip()
    m = _STATUS_LEAD.match(s) or _STATUS_TEXT.search(s)  # the leading status first: later text may quote another
    if m:
        return int(m.group(1))
    start = s.find("{")
    if start >= 0:
        try:
            body, _ = json.JSONDecoder().raw_decode(s, start)
        except ValueError:
            return None
        if isinstance(body, dict):
            if isinstance(body.get("status"), int) and 100 <= body["status"] <= 599:
                return body["status"]
            msg = body.get("message")
            m = _STATUS_LEAD.match(msg) if isinstance(msg, str) else None
            return int(m.group(1)) if m else None
    return None


def marker(uid: str) -> str:
    """The hidden line that ends a posted review body: how a retry finds a round that is on the host already."""
    return f"<!-- review-uid:{uid} -->"


def ends_with_marker(body: str | None, uid: str) -> bool:
    """True when the marker is the last line of the body, alone on it. A comment that only quotes it is not the round."""
    lines = (body or "").rstrip().splitlines()
    return bool(lines) and lines[-1] == marker(uid)


class Forge(Protocol):
    def find_pr(self, branch: str) -> int | None: ...
    def find_posted(self, pr: int, review: dict, uid: str, known: dict[int, int]) -> dict | None:
        """The round `uid` when it is on the pull request already (found by its marker), in the shape of
        `post_review`; None when it is not. `known`: comment ids an earlier try recorded."""
        ...
    def post_review(self, pr: int, review: dict, uid: str, done: dict[int, int] | None = None,
                    on_comment: Callable[[int, int], None] | None = None) -> dict:
        """Returns {"review_id": int, "comments": {finding index: comment id}}. `done` and `on_comment` are for a host
        that posts one comment at a time: ids already posted, and a callback for each new one."""
        ...
    def reply(self, pr: int, comment_id: int, body: str) -> None: ...
    def resolve_threads(self, pr: int, comment_ids: list[int]) -> int:
        """Resolve the open threads that start with one of the comments. Returns how many were resolved."""
        ...


if TYPE_CHECKING:
    # The test fakes are held to this protocol: one typed assignment per fake that mypy checks, so `mypy src` - the
    # run CI and prepush do - fails when a fake differs from Forge, the same way the FakeGate pin in workers/base.py
    # works. The fakes' own modules carry ignore_errors in pyproject (their pre-existing errors are not about
    # annotations); the assignment error is reported here. When it fails, fix the fake in the test module it names.
    from tests.test_review_post import FakeForge as ReviewPostFakeForge
    from tests.test_review_post_flow import FakeForge as FlowFakeForge

    _review_post_fake_satisfies_protocol: Forge = ReviewPostFakeForge()
    _flow_fake_satisfies_protocol: Forge = FlowFakeForge()


# text ------------------------------------------------------------------------------------------------------------

_HOME = re.compile(r"(?<![\w.~/-])" + HOME.pattern, re.I)  # /home/Alex/ is a home path too


def clean(text: str | None) -> str:
    """Drop attribution lines and replace home paths (any user, Linux, macOS and Windows) with ~/. Only a path that
    starts at a path start is touched, so /mnt/home/x/ stays as it is."""
    lines = [ln for ln in (text or "").splitlines() if not ATTRIBUTION.search(ln)]
    return privacy.scrub_paths(_HOME.sub("~/", "\n".join(lines))).strip()


def repo_path(file: str | None, root: str | Path | None = None) -> str | None:
    """The finding's file as a path inside the repo, or None when it cannot be made one (a path outside the repo,
    a Windows path, a path with `..`)."""
    s = (file or "").strip()
    if not s or re.match(r"^[A-Za-z]:[\\/]", s) or "\\" in s:
        return None
    if s.startswith("/"):
        base = str(root).rstrip("/") + "/" if root else ""
        if not base or not s.startswith(base):
            return None
        s = s[len(base):]
    s = s.removeprefix("./")
    return None if not s or ".." in s.split("/") else s


def _has_line(f: dict) -> bool:
    return isinstance(f.get("line"), int) and f["line"] > 0


def _label(f: dict) -> str:
    labels = {"blocking": "**Blocking.**", "should-fix": "**Should-fix.**", "nit": "**Nit.**"}
    return labels.get(str(f.get("severity")), "**Advisory.**")  # a stored row with the older advisory keeps its label


def split_findings(review: dict, root: str | Path | None = None,
                   diff: dict[str, set[int]] | None = None) -> tuple[list[dict], list[dict]]:
    """(inline comments, findings for the body). A finding is inline when it has a repo path and a line, and, when
    `diff` is known, that line is in the PR diff (GitHub rejects the whole review otherwise). `index` is the
    finding's place in the review. A late round has no inline comments: the lines can be others by now."""
    if review.get("late"):
        return [], list(review.get("findings") or [])
    inline, rest = [], []
    for i, f in enumerate(review.get("findings") or []):
        path = repo_path(f.get("file"), root)
        if path and _has_line(f) and (diff is None or f["line"] in diff.get(path, ())):
            inline.append({"index": i, "path": path, "line": f["line"], "side": "RIGHT",
                           "body": f"{_label(f)} {clean(f.get('text'))}"})
        else:
            rest.append(f)
    return inline, rest


def review_body(review: dict, rest: list[dict] | None = None, root: str | Path | None = None,
                uid: str | None = None) -> str:
    """The verdict, the summary and the findings that are not inline comments. With `uid` the body ends with the
    round's hidden marker. A late round (`late`: the reviewed commit) says that it covers no newer commit."""
    if rest is None:
        rest = split_findings(review, root)[1]
    verdict, late = VERDICTS.get(review.get("verdict", ""), "comment"), review.get("late")
    out = [f"Verdict: {verdict}", "", clean(review.get("summary"))]
    if late:
        out[0] = f"Verdict for commit {late[:12]} only: {verdict}\nThis review was posted later. It does not cover any newer commit."
    if rest:
        lines = []
        for f in rest:
            # a path that cannot be made repo-relative keeps only its file name: no folders of the machine
            path = repo_path(f.get("file"), root) or re.split(r"[\\/]", str(f.get("file") or "").strip())[-1]
            where = f"`{path}{':' + str(f['line']) if _has_line(f) else ''}` " if path else ""
            lines.append(f"- {_label(f)} {where}{clean(f.get('text'))}")
        out += ["", "Other findings:"] + lines
    body = "\n".join(out).strip()
    return f"{body}\n\n{marker(uid)}" if uid else body


def _patch_lines(patch: str | None):
    """(new line, old line or None) of each line of a unified diff that exists on the new side: an added line has no
    old line, an unchanged (context) line has both."""
    old = new = 0
    for ln in (patch or "").splitlines():
        m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", ln)
        if m:
            old, new = int(m.group(1)), int(m.group(2))
        elif ln.startswith("\\"):
            continue
        elif ln.startswith("-"):
            old += 1
        elif new:
            yield new, (None if ln.startswith("+") else old)
            new += 1
            if not ln.startswith("+"):
                old += 1


def diff_lines(files: list[dict]) -> dict[str, set[int]]:
    """From the PR files (with `patch`): path -> the new-side line numbers a comment can be placed on."""
    out: dict[str, set[int]] = {}
    for f in files:
        if f.get("filename"):
            out.setdefault(f["filename"], set()).update(n for n, _ in _patch_lines(f.get("patch")))
    return out


def context_old_lines(files: list[dict]) -> dict[str, dict[int, int]]:
    """From the PR files: path -> {new line: old line} for the unchanged lines of the diff. GitLab needs both numbers
    for a comment on such a line."""
    out: dict[str, dict[int, int]] = {}
    for f in files:
        if f.get("filename"):
            out.setdefault(f["filename"], {}).update({n: o for n, o in _patch_lines(f.get("patch")) if o is not None})
    return out


# the saved file --------------------------------------------------------------------------------------------------

def review_path(data_dir: Path | str, project_id: str, task_id: str, uid: str) -> Path:
    return Path(data_dir) / "reviews" / project_id / task_id / f"{uid}.json"


def save_review(data_dir: Path | str, project_id: str, task_id: str, uid: str, review: dict) -> Path:
    """Save the review in the data folder. No link below the data folder is followed (ReadError)."""
    p = review_path(data_dir, project_id, task_id, uid)
    Path(data_dir).mkdir(parents=True, exist_ok=True)  # the operator's folder, the root of the write
    write_bytes_under(data_dir, p.relative_to(data_dir).parent.parts, p.name,
                      json.dumps(review, indent=2, ensure_ascii=False).encode())
    return p


def load_review(path: Path | str) -> dict:
    return json.loads(read_text_safe(path))


# GitHub ----------------------------------------------------------------------------------------------------------

def default_runner(argv, stdin=None, cwd=None, *, env):
    """Run gh or glab with exactly `env`. There is no default: the process env is never copied to the child, and
    `env=None` (which subprocess reads as "inherit") is refused. The tool cannot reach the server's terminal."""
    if env is None:
        raise ForgeError("no env given for the tool")
    given: dict = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run(argv, **given, capture_output=True, text=True, cwd=cwd, timeout=60, env=env,
                          start_new_session=True)


def require_token(token: str | None) -> str:
    """The one place that decides what happens without a forge token: the call fails closed, with no fallback to the
    login of the machine."""
    if not token or not token.strip():
        raise ForgeError("no forge token configured for this project")
    return token


def run_tool(runner: Runner, tool: str, argv: list[str], *, stdin: str | None, token: str | None,
             data_dir: Path | str | None, as_it_is: bool = False) -> subprocess.CompletedProcess:
    """Every gh and glab call goes through here: the token is required, the child gets the fixed env of `tool_env`
    and runs in a NEUTRAL cwd, an empty 0700 dir of moshpit that is also its HOME and is removed after the call. It
    never runs in a clone: the tool would read the repository and host from the clone's git config.

    Text is posted only as JSON on stdin, where `_quiet` neutralises it; text in the arguments is refused. A credential in
    it is refused too (CredentialFound). `as_it_is`: the text holds a person's own words, so it is not neutralised; the
    caller has cleaned what moshpit adds to it."""
    token = require_token(token)
    if not _no_text_in(argv):
        raise ForgeError("text is posted as JSON input only")
    if stdin is not None:
        try:
            payload = json.loads(stdin)
        except ValueError:
            raise ForgeError("the input of a forge call is not JSON")
        refuse_credential(payload)
        stdin = json.dumps(payload if as_it_is else _quiet(payload))
    root = _private_dir(Path(data_dir) if data_dir is not None else None)
    with tempfile.TemporaryDirectory(prefix="moshpit-gh-", dir=root) as home:
        return runner([tool, *argv], stdin=stdin, cwd=home, env=tool_env(tool, token, home, str(root)))


def asked_first(runner: Runner, ask: Callable[[], None]) -> Runner:
    """A runner for `run_tool` that calls `ask` before each start; what `ask` raises stops the call."""
    def run(argv, **kw):
        ask()
        return runner(argv, **kw)
    return run


# The only flags and `-f`/`-F` field names in use. Anything else is refused, in whatever form it is written.
_FLAGS = {"-", "-f", "-F", "-H", "-R", "--method", "--input", "--paginate", "--slurp", "--hostname", "--head", "--state",
          "--json", "--limit", "--undo"}
_FIELDS = {"owner", "name", "pr", "after", "query", "id"}
_QUERY_TEXT = re.compile(r"[?&](?:body|title|description|message|commit_message)(?:\[\])?=")


def _no_text_in(argv: list[str]) -> bool:
    for before, a in zip(["", *argv], argv, strict=False):
        if (a.startswith("-") and a not in _FLAGS) or _QUERY_TEXT.search(a):
            return False
        if before in ("-f", "-F") and a.split("=", 1)[0] not in _FIELDS:
            return False
        if before == "--input" and a != "-":
            return False
    return True


# Keys of a payload that hold a name or a place, not text. Every other string is text, so a new field is covered.
_NOT_TEXT = {"head", "base", "path", "old_path", "new_path", "side", "event", "position_type", "base_sha",
             "start_sha", "head_sha"}


def refuse_credential(value) -> None:
    """Raises CredentialFound when any string in `value` has one, by the rules of the push. Read as it is written, and
    without the joiner that `neutralise` can have put into it already (`_joined`)."""
    if isinstance(value, dict):
        for v in value.values():
            refuse_credential(v)
    elif isinstance(value, list):
        for v in value:
            refuse_credential(v)
    elif isinstance(value, str):
        for text in dict.fromkeys((value, *_joined(value))):  # each text once: most have no joiner
            if kind := push_scan.credential_in(text):
                raise CredentialFound(kind)


def _joined(value: str) -> list[str]:
    """The text without its joiners; then the same with a space where a joiner stood right before the start of a key: a
    letter in front of the joiner is not a part of that key."""
    parts = value.split(_ZWJ)
    text, stood = "".join(parts), set(accumulate(len(p) for p in parts[:-1]))
    cuts = [0, *(at for at in privacy.key_starts(text) if at in stood), len(text)]
    return [text, " ".join(text[a:b] for a, b in pairwise(cuts))]


def _quiet(value, key: str = ""):
    if isinstance(value, dict):
        return {k: _quiet(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_quiet(v, key) for v in value]
    return neutralise(value) if isinstance(value, str) and key not in _NOT_TEXT else value


_THREADS = ("query($owner:String!,$name:String!,$pr:Int!,$after:String){repository(owner:$owner,name:$name)"
            "{pullRequest(number:$pr){reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor}"
            "nodes{id isResolved comments(first:1){nodes{databaseId}}}}}}}")
_RESOLVE = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id}}}"


class GitHub:
    def __init__(self, runner: Runner = default_runner, cwd: str | Path | None = None, *, repo: str | None = None,
                 token: str | None = None, data_dir: Path | str | None = None):
        """`repo` is owner/name from the forge section. `cwd` is the clone, used only to show finding paths relative
        to it: gh never runs there (a clone's git config is written by the agent)."""
        self.run, self.cwd, self.repo, self.token, self.data_dir = runner, cwd, repo, token, data_dir

    def _gh(self, *argv: str, stdin: str | None = None):
        if not self.repo or self.repo.count("/") != 1:
            raise ForgeError("no repository configured for this project")
        owner, name = self.repo.split("/")
        args = [a.replace("{owner}", owner).replace("{repo}", name) for a in argv]  # never filled in by gh from a clone
        if args[0] == "pr":
            args += ["-R", self.repo]
        r = run_tool(self.run, "gh", args, stdin=stdin, token=self.token, data_dir=self.data_dir)
        if r.returncode != 0:
            raise ForgeError(f"gh {argv[0]} failed: {clean(r.stderr or r.stdout)[:300]}",
                             http_status(f"{r.stderr}\n{r.stdout}"))
        try:
            return json.loads(r.stdout) if r.stdout.strip() else {}
        except ValueError as e:
            raise ForgeError(f"gh {argv[0]} gave no JSON: {e}")

    def _list(self, endpoint: str, strict: bool = False) -> list[dict]:
        """Every item of a list endpoint, all pages. `strict`: an answer that is no list, also an empty one, is an error."""
        pages = self._gh("api", endpoint, "--paginate", "--slurp")
        if strict and not isinstance(pages, list):
            raise ForgeError("gh api gave no list")
        out: list[dict] = []
        for page in pages if isinstance(pages, list) else [pages]:
            out += [x for x in (page if isinstance(page, list) else [page]) if isinstance(x, dict) and x]
        return out

    def find_pr(self, branch: str) -> int | None:
        rows = self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number", "--limit", "1")
        return int(rows[0]["number"]) if rows else None

    def _send(self, pr: int, review: dict, diff: dict[str, set[int]] | None,
              uid: str | None) -> tuple[int, list[dict]]:
        cs, rest = split_findings(review, self.cwd, diff)
        payload = {"event": "COMMENT", "body": review_body(review, rest, self.cwd, uid),
                   "comments": [{k: c[k] for k in ("path", "line", "side", "body")} for c in cs]}
        if review.get("late"):  # without it GitHub shows the review on the newest commit
            payload["commit_id"] = review["late"]
        rid = self._gh("api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews", "--method", "POST", "--input", "-",
                       stdin=json.dumps(payload))["id"]
        return rid, cs

    def find_posted(self, pr: int, review: dict, uid: str, known: dict[int, int]) -> dict | None:
        """The review of round `uid` when the pull request has it (its body holds the marker), else None."""
        for r in self._list(f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews", strict=True):
            if ends_with_marker(r.get("body"), uid):
                return self._with_comments(pr, r["id"], split_findings(review, self.cwd)[0])
        return None

    def post_review(self, pr: int, review: dict, uid: str | None = None, done: dict[int, int] | None = None,
                    on_comment: Callable[[int, int], None] | None = None) -> dict:
        """Post the review. Findings whose line is not in the PR diff go in the body; when GitHub still answers 422
        the review is posted again with every finding in the body, so the round is always posted. The body ends with
        the round's marker. Returns {review_id, comments: {finding index: comment id}}; when the comment list cannot
        be read afterwards the review still counts as posted, with comments {} and unknown_comments True."""
        diff: dict[str, set[int]] | None = None
        try:
            if not review.get("late"):  # it has no inline comments
                diff = diff_lines(self._list(f"repos/{{owner}}/{{repo}}/pulls/{pr}/files"))
        except ForgeError:
            pass  # the 422 retry below covers it
        try:
            rid, cs = self._send(pr, review, diff, uid)
        except ForgeError as e:
            if e.status != 422 or review.get("late"):  # a late round has them all in the body already
                raise
            rid, cs = self._send(pr, review, {}, uid)  # an empty diff: every finding goes in the body
        return self._with_comments(pr, rid, cs)

    def _with_comments(self, pr: int, rid: int, cs: list[dict]) -> dict:
        ids: dict[int, int] = {}
        if not cs:
            return {"review_id": rid, "comments": ids}
        try:
            posted = self._list(f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews/{rid}/comments")
        except ForgeError:
            return {"review_id": rid, "comments": ids, "unknown_comments": True}
        for c in cs:  # match by file and line; two findings on one line take the posted ones in order
            for p in posted:
                if p.get("id") and p["id"] not in ids.values() and p.get("path") == c["path"] and p.get("line") == c["line"]:
                    ids[c["index"]] = p["id"]
                    break
        return {"review_id": rid, "comments": ids}

    def reply(self, pr: int, comment_id: int, body: str) -> None:
        self._gh("api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/comments/{comment_id}/replies", "--method", "POST",
                 "--input", "-", stdin=json.dumps({"body": clean(body)}))

    def _threads(self, pr: int) -> list[dict]:
        out: list[dict] = []
        after = None
        while True:
            extra: list[str] = ["-f", f"after={after}"] if after else []  # -f: a cursor is a string, never typed
            data = self._gh("api", "graphql", "-f", "owner={owner}", "-f", "name={repo}", "-F", f"pr={pr}", *extra,
                            "-f", f"query={_THREADS}")
            conn = data["data"]["repository"]["pullRequest"]["reviewThreads"]
            out += conn["nodes"]
            info = conn.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return out
            after = info["endCursor"]

    def resolve_threads(self, pr: int, comment_ids: list[int]) -> int:
        n = 0
        for t in self._threads(pr):
            first = (t["comments"]["nodes"] or [{}])[0].get("databaseId")
            if not t["isResolved"] and first in comment_ids:
                self._gh("api", "graphql", "-f", f"query={_RESOLVE}", "-f", f"id={t['id']}")
                n += 1
        return n


def for_config(cfg, runner: Runner = default_runner, root: str | Path | None = None, *, token: str | None,
               data_dir: Path | str | None) -> Forge:
    """The forge client of a project's forge section (`forge_config.ForgeConfig`): its kind, host and owner/repo are
    the target of every call. `root` is the clone, used only to show finding paths relative to it; nothing runs there.
    The calls use the project's `token` and the fixed env, or fail when there is no token."""
    if cfg.kind == "gitlab":
        from moshpit.integrations.gitlab import GitLab  # gitlab.py imports this module
        return GitLab(runner, root, repo=cfg.owner_repo, host=cfg.host, token=token, data_dir=data_dir)
    return GitHub(runner, root, repo=cfg.owner_repo, token=token, data_dir=data_dir)


# Pull request of the forge flow (GitHub) -------------------------------------------------------------------------
# The project's own token goes to `gh` in GH_TOKEN, in the env of that one subprocess. The env holds nothing else
# from the machine's login. The adapter returns a result and writes audit rows; it never writes task columns.

_TOKEN_SHAPES = re.compile(r"(gh[pousr]_[A-Za-z0-9]{10,}|github_pat_\w+)")
_ABS_PATH = re.compile(r"(?<![\w:/.~-])/(?:[\w.@+-]+/)+[\w.@+-]*")
_REFUSED = {400, 401, 403, 404, 405, 409, 410, 422}  # the forge answered and said no; the rest is "unreachable"


GH_PATH = "/usr/local/bin:/usr/bin:/bin"  # fixed: a PATH of the machine's login could put another `gh` first
CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")


def _ca_bundle() -> str | None:
    return next((b for b in CA_BUNDLES if Path(b).is_file()), None)


def tool_env(tool: str, token: str, home: str, tmpdir: str) -> dict[str, str]:
    """The env of one `gh` or `glab` call, built from FIXED values; the process env is not read at all. So no proxy
    name (a proxy URL can hold a password, and a proxy sees the token), no SSL_CERT_*, no machine PATH. `home` is an
    empty directory: HOME and the tool's config dir point to it, so the tool has no login of the machine to fall
    back to when the token is refused. `tmpdir` is a private dir of moshpit and the ceiling of git's search for a
    repository: when the data dir sits inside a repository, the tool does not climb into it and read its origin."""
    env = {"PATH": GH_PATH, "LANG": "C.UTF-8", "TMPDIR": tmpdir, "HOME": home, "GIT_CEILING_DIRECTORIES": tmpdir,
           **privacy.NO_LFS_DOWNLOAD}  # `gh` and `glab` run git themselves
    if tool == "gh":
        env |= {"GH_CONFIG_DIR": home, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    elif tool == "glab":
        env |= {"GLAB_CONFIG_DIR": home, "GITLAB_TOKEN": token, "NO_PROMPT": "1", "GLAB_CHECK_UPDATE": "false"}
    else:
        raise ForgeError("unknown forge tool")
    bundle = _ca_bundle()
    if bundle:
        env["SSL_CERT_FILE"] = bundle  # the system bundle, by its fixed path
    return env


def _private_dir(data_dir: Path | None) -> Path:
    """<data dir>/gh: moshpit's own scratch dir for `gh`, created 0700 and refused when it is not a real dir of this
    user with mode 0700 (the messages name the condition, never the path)."""
    if data_dir is None:
        raise ForgeError("no data dir for the gh scratch dir")
    d = Path(data_dir) / "gh"
    d.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = d.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ForgeError("the gh scratch dir is a symlink or not a directory")
    if st.st_uid != os.getuid():
        raise ForgeError("the gh scratch dir is not owned by this user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise ForgeError(f"the gh scratch dir has mode {stat.S_IMODE(st.st_mode):04o}, not 0700")
    return d


def safe_reason(text: str | None, token: str | None = None) -> str:
    """Short text for an audit row or an error result: no token, no absolute path, no attribution."""
    s = str(text or "")
    if token:
        s = s.replace(token, "***")
    s = _TOKEN_SHAPES.sub("***", s)
    return _ABS_PATH.sub("<path>", clean(s)).replace("\n", " ")[:300]


# How a reason starts that moshpit wrote itself, so a page may show it. Any other can hold words of `gh` or the server.
CREDENTIAL = "the title or the description of the task has a credential"
TOKEN_REFUSED = "token file refused: "
TITLE_MAX = 256
BODY_MAX = 65_000  # GitHub refuses 65536 and more
_ZWJ = "\u200d"
# "fixes #1", "Closes: org/repo#2", "resolved https://github.com/o/r/issues/3": each closes an issue when the PR merges.
# GitLab also takes "closing", "fixing", "resolving", "implements" and the word "issue" before the reference.
# ASCII classes only: a Unicode-aware `\b` or `\w` treats an accented letter as part of the word, and GitHub does not.
# A repository path before `#1` has no slash, one or several, and at most 500 characters: without a bound the time grows
# with the square of the length.
# The keyword may be wrapped in markdown (`**Fixes**`), and anything up to 8 characters that are not a letter, a digit,
# `#`, `[` or `<` may stand between it and the reference: `#1`, `GH-1`, `[#1](url)`, `<url>` or a URL.
CLOSING_KEYWORD = re.compile(r"(?<![A-Za-z0-9])(clos(?:e|es|ed|ing)|fix(?:es|ed|ing)?|resolv(?:e|es|ed|ing)"
                             r"|implement(?:s|ed|ing)?)(?![A-Za-z0-9])"
                             r"([^A-Za-z0-9#\[<]{0,8})"
                             r"(?=(?:issues?[ \t]+)?"
                             r"(?:[A-Za-z0-9_./-]{0,500}#\d|GH-\d|\[|<|https?://))", re.I | re.ASCII)
_MENTION = re.compile(r"(?<![A-Za-z0-9])@(?=[A-Za-z0-9_])", re.ASCII)
# The host reads `&#64;` or `&commat;` as `@`: the joiner goes inside the reference, so the host shows it as written.
_CHAR_REF = re.compile(r"&(#(?=[0-9]|[xX][0-9A-Fa-f])|(?=[A-Za-z][A-Za-z0-9]*;))")
_SLASH = re.compile(r"((?:^|[\r\n])[^\S\r\n]*)/(?=[A-Za-z])")  # GitLab runs "/merge" on its own line as a command


def neutralise(text: str) -> str:
    """Agent text must not close an issue, ping a person or run a command: a zero-width joiner breaks the keyword, the
    `@`, a character reference and a line that starts with a slash. A second pass changes nothing. Code blocks are not
    told apart, so a copied line of code may carry the invisible joiner."""
    text = _CHAR_REF.sub(rf"&\1{_ZWJ}", text)
    text = CLOSING_KEYWORD.sub(lambda m: f"{m.group(1)[0]}{_ZWJ}{m.group(1)[1:]}{m.group(2)}", text)
    return _SLASH.sub(rf"\1{_ZWJ}/", _MENTION.sub(f"@{_ZWJ}", text))


def pr_title(task: dict) -> str:
    return neutralise(_ABS_PATH.sub("<path>", clean(f"{task['id']}: {task['title']}")).replace("\n", " "))[:TITLE_MAX].rstrip()


def pr_body(task: dict, criteria: list[str] | None = None, about: str = "") -> str:
    """`about` as it is (flow/pr_text.py), then the task summary and its acceptance criteria, scrubbed of absolute paths and AI attribution, without a
    closing keyword or a mention, and shorter than BODY_MAX."""
    parts = [clean(task.get("description"))]
    items = [c for c in (clean(c) for c in criteria or []) if c]
    if items:
        parts.append("Acceptance criteria:\n" + "\n".join(f"- {c}" for c in items))
    text = neutralise(_ABS_PATH.sub("<path>", "\n\n".join(p for p in parts if p)))
    text = text.replace("moshpit:changes", "moshpit\u200d:changes")  # the markers of `about` (flow/pr_text.py) stay the only ones
    return "\n\n".join(p for p in (about, text) if p)[:BODY_MAX]


def _classify(e: Exception) -> str:
    return "refused" if isinstance(e, ForgeError) and e.status in _REFUSED else "unreachable"


class GitHubPulls:
    """Find, create and ready a pull request on one repository with one token."""

    def __init__(self, owner_repo: str, token: str, runner: Runner = default_runner, data_dir: Path | None = None):
        self.repo, self.token, self.run, self.data_dir = owner_repo, token, runner, data_dir

    def _gh(self, *argv: str, stdin: str | None = None, as_it_is: bool = False):
        r = run_tool(self.run, "gh", list(argv), stdin=stdin, token=self.token, data_dir=self.data_dir, as_it_is=as_it_is)
        if r.returncode != 0:
            raise ForgeError(f"gh {argv[0]} failed: {safe_reason(r.stderr or r.stdout, self.token)}",
                             http_status(f"{r.stderr}\n{r.stdout}"))
        try:
            return json.loads(r.stdout) if r.stdout.strip() else {}
        except ValueError as e:
            raise ForgeError(f"gh {argv[0]} gave no JSON: {type(e).__name__}")

    def find(self, branch: str) -> dict | None:
        head = urllib.parse.quote(f"{self.repo.split('/')[0]}:{branch}", safe="")
        rows = self._gh("api", f"repos/{self.repo}/pulls?head={head}&state=open&per_page=5")
        rows = [r for r in rows if isinstance(r, dict) and r.get("number")] if isinstance(rows, list) else []
        return rows[0] if rows else None

    def create(self, branch: str, base: str, title: str, body: str, draft: bool) -> dict:
        payload = {"title": title, "head": branch, "base": base, "body": body, "draft": draft}
        return self._gh("api", f"repos/{self.repo}/pulls", "--method", "POST", "--input", "-",
                        stdin=json.dumps(payload))

    def create_pr(self, branch: str, base: str, title: str, body: str, draft: bool = True) -> dict:
        """Find-or-create by head branch. {number, url, created}. An open pull request is reused whatever its
        draft state; a refusal that says one exists now (a race) finds it instead."""
        found = self.find(branch)
        if found:
            return {"number": int(found["number"]), "url": found.get("html_url", ""), "created": False}
        try:
            made = self.create(branch, base, title, body, draft)
        except ForgeError as e:
            if e.status == 422:
                found = self.find(branch)
                if found:
                    return {"number": int(found["number"]), "url": found.get("html_url", ""), "created": False}
            raise
        return {"number": int(made["number"]), "url": made.get("html_url", ""), "created": True}

    def change_body(self, number: int, change: Callable[[str], str | None]) -> str:
        """Write the text that `change` makes of the present one, all of it as it is. Returns what happened. Nothing is
        written when the pull request is closed, `change` gives None or the same, or the text would be too long."""
        pr = self._gh("api", f"repos/{self.repo}/pulls/{number}")
        if pr.get("state") != "open":
            return CLOSED
        old = str(pr.get("body") or "")
        new = change(old)
        if new is None:
            return "not written: the text does not have both markers of moshpit once and in order"
        if new == old:
            return "no change"
        if len(new) > BODY_MAX:
            return "not written: the text would be too long"
        self._gh("api", f"repos/{self.repo}/pulls/{number}", "--method", "PATCH", "--input", "-",
                 stdin=json.dumps({"body": new}), as_it_is=True)
        return "changed"

    def mark_ready(self, number: int) -> None:
        self._gh("pr", "ready", str(number), "-R", self.repo)

    def mark_draft(self, number: int) -> None:
        self._gh("pr", "ready", str(number), "--undo", "-R", self.repo)


def _audit_pr(conn, project: dict, task: dict, step: str, outcome: str, reason: str) -> None:
    action = "forge pr text" if step == "text" else "forge pr"  # the page reads the last "forge pr" row
    audit.record(conn, project["id"], action, "task", task["id"],
                 {"task": task["id"], "step": step, "outcome": outcome, "reason": reason},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def _try_audit(conn, project: dict, task: dict, step: str, outcome: str, reason: str) -> None:
    """The audit row of a step. A failed write (database locked) is logged, never raised: the step's result stands."""
    try:
        _audit_pr(conn, project, task, step, outcome, reason)
    except Exception as e:
        log.warning("forge pr audit row not written: %s", type(e).__name__)
        try:
            conn.rollback()
        except Exception:
            pass


def _guarded(conn, project: dict, task: dict, cfg, step: str, runner: Runner, call, done) -> dict:
    """Run `call(GitHubPulls)` and return {ok, ...} or {ok: False, kind, reason}. Raises only Stopped: no call was made, so
    nothing failed. Else one audit row; `done(result)` is its reason on success."""
    token = None
    if conn.in_transaction:  # the audit row commits: never commit a transaction the caller left open
        return {"ok": False, "kind": "in_transaction", "reason": "called inside an open database transaction"}
    try:
        if cfg.kind != "github" or cfg.host != "github.com":
            reason = f"{cfg.kind} pull requests on {cfg.host} are not supported yet"
            _try_audit(conn, project, task, step, "skipped", reason)
            return {"ok": False, "kind": "unsupported", "reason": reason}
        try:
            token = cfg.token()
        except ValueError as e:  # TokenFileError: its text has no path and no token
            reason = f"{TOKEN_REFUSED}{e}"
            _try_audit(conn, project, task, step, "refused", reason)
            return {"ok": False, "kind": "refused", "reason": reason}
        got = call(GitHubPulls(cfg.owner_repo, token, runner, data_dir_of(conn)))
    except Stopped:
        raise
    except Exception as e:  # incl. a timeout or a missing gh: the caller gets a result, never an exception
        kind = _classify(e)
        reason = safe_reason(str(e) if isinstance(e, ForgeError) else f"{type(e).__name__}: {e}", token)
        _try_audit(conn, project, task, step, "refused" if kind == "refused" else "failed", reason)
        return {"ok": False, "kind": kind, "reason": reason}
    _try_audit(conn, project, task, step, "ok", done(got))
    return {"ok": True, **got}


def open_pr(conn, project: dict, task: dict, cfg, *, runner: Runner = default_runner,
            criteria: list[str] | None = None, about: str = "", draft: bool = True) -> dict:
    """Find or create the task's pull request (head `task/<id>`, base the project's main branch). Returns
    {ok: True, number, url, created} or {ok: False, kind: unreachable|refused|unsupported|in_transaction, reason}.
    in_transaction: the caller has a database write open; nothing was called or committed. A credential in the text
    is a refusal before any call."""
    def call(gh: GitHubPulls) -> dict:
        # The text as written: the cleaning only removes and replaces, so it can hide a key from the check, not make one.
        raw = "\n".join([task["title"], task.get("description") or "", *(criteria or []), about])
        if kind := push_scan.credential_in(raw):
            raise ForgeError(f"{CREDENTIAL} ({kind})")
        return gh.create_pr(task.get("branch") or f"task/{task['id']}", project["main_branch"], pr_title(task),
                            pr_body(task, criteria, about), draft)
    return _guarded(conn, project, task, cfg, "create", runner, call,
                    lambda got: "created" if got["created"] else "reused an open pull request")


def change_text(conn, project: dict, task: dict, cfg, number: int, about: str, change: Callable[[str], str | None], *,
                runner: Runner = default_runner) -> dict:
    """Write the text of the task's pull request again, as `change` makes it with `about`, which is
    clean already. Returns {ok, what} or {ok: False, kind, reason}."""
    def call(gh: GitHubPulls) -> dict:
        if kind := push_scan.credential_in(about):
            raise ForgeError(f"{CREDENTIAL} ({kind})")
        return {"what": gh.change_body(number, change)}
    return _guarded(conn, project, task, cfg, "text", runner, call, lambda got: got["what"])


CLOSED = "the pull request is closed on GitHub"  # or merged
_NOT_OPEN = re.compile(r"is (?:closed|merged)\. Only draft pull requests")  # what `gh pr ready` says then


def mark_ready(conn, project: dict, task: dict, cfg, number: int, *, runner: Runner = default_runner) -> dict:
    """Take the pull request out of draft. Returns {ok: True, number} or {ok: False, kind, reason}; kind is
    unreachable, refused, unsupported or in_transaction (the caller has a database write open: nothing was called)."""
    def call(gh: GitHubPulls) -> dict:
        try:
            gh.mark_ready(number)
        except ForgeError as e:
            if _NOT_OPEN.search(str(e)):
                raise ForgeError(CLOSED) from None
            raise
        return {"number": number}
    return _guarded(conn, project, task, cfg, "ready", runner, call, lambda got: "marked ready")


def mark_draft(conn, project: dict, task: dict, cfg, number: int, *, runner: Runner = default_runner) -> dict:
    """Put the pull request back to draft. Returns {ok: True, number} or {ok: False, kind, reason}, as `mark_ready`."""
    def call(gh: GitHubPulls) -> dict:
        gh.mark_draft(number)
        return {"number": number}
    return _guarded(conn, project, task, cfg, "draft", runner, call, lambda got: "back to draft")
