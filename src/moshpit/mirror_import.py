"""The imports from the agent clone into the mirror, by exact sha: the clone's main (the first step of the bootstrap)
and a task branch.

The clone's main is only a claim: it lands in `refs/moshpit/holding/main`, never in the mirror's main. A later step
compares it with the forge's main, or a human confirms it. The import never rewrites a set holding ref. Only `setup`
drops it, while the mirror has no main, and a confirm takes only the sha held at that moment.

A task branch is a claim too, but it goes straight to `refs/heads/task/<id>`: only forward from what the mirror
holds, and only with history in common with the mirror's main.

The clone is read twice, both times inside the project-command sandbox: the sha (`gitsafe.run_agent`), then the
objects (`gitsafe.fetch_import`). The mirror's lock is held for the whole import. A refusal is an `ImportRefused`
with a fixed category and a fixed text, never a path or git's output. The caller writes the audit row.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from moshpit import branchname, gitsafe, mirror, sandbox
from moshpit.safe_read import unlink_under

HOLDING = "refs/moshpit/holding/main"
COMPARED = "refs/moshpit/compared/main"  # written by `mirror_setup`
INCOMING = "refs/moshpit/incoming"  # + `/main` or `/<task id>`
TIMEOUT_S = 300  # the fetch; the runner kills git and the sandbox when it is over

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")  # what a task push takes
_NONE = "0" * 40  # the old value of a ref that must not exist yet


class ImportRefused(mirror.MirrorUnavailable):
    """An import that did not happen: same shape as `MirrorUnavailable` (`category`, `state`)."""


def _value(m: Path, ref: str) -> str:
    return gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[ref]).stdout.strip()


def _claimed_head(repo: Path | str, branch: str, data_dir: Path | str, missing: str,
                  borrowed_from: Path | str | None = None) -> str:
    r = gitsafe.run_agent(repo, "rev-parse", "--verify", "--quiet", operation="read_head", borrowed_from=borrowed_from,
                          refs=[f"refs/heads/{branch}^{{commit}}"], data_dir=data_dir)
    sha = r.stdout.strip()
    if r.returncode != 0 or not _SHA.match(sha):
        raise ImportRefused(missing)
    return sha


@contextmanager
def _clone_refusals(data_dir: Path | str) -> Iterator[None]:
    """The runner's refusals of the clone, as import categories."""
    try:
        yield
    except gitsafe.SandboxUnavailable:  # also how the runner reports a repo the sandbox will not bind
        try:
            sandbox.secret_paths(Path(data_dir))
        except sandbox.SecretsUnknown as e:
            raise ImportRefused("push_keys", e.message) from None
        raise ImportRefused("agent_repo" if sandbox.available()[0] else "no_sandbox") from None
    except gitsafe.AgentRepoRefused:
        raise ImportRefused("agent_repo") from None
    except gitsafe.PackTooLarge:
        raise ImportRefused("too_large") from None


# What a killed git leaves in the mirror: partial packs and objects, a pack's keep file, a lock on a ref moshpit writes.
_LEFTOVERS = ("objects/pack/tmp_*", "objects/??/tmp_obj_*", "objects/pack/*.keep", f"{INCOMING}/*.lock",
              "refs/heads/task/*.lock", f"{HOLDING}.lock", "refs/moshpit/forge/main.lock", f"{COMPARED}.lock",
              "refs/moshpit/seen/*/main.lock", "refs/moshpit/pushed/*/task/*.lock",
              "refs/moshpit/plan/*.lock", "refs/moshpit/pushed/*/plan/*.lock", "HEAD.lock")


def drop_leftovers(m: Path, main_branch: str | None = None) -> None:
    """Only under the mirror locks: no other git writes in the mirror then. With `main_branch`, main's lock too."""
    for pattern in (*_LEFTOVERS, *([f"refs/heads/{main_branch}.lock"] if main_branch else [])):
        for p in m.glob(pattern):
            unlink_under(m, p.relative_to(m).parts[:-1], p.name)


@contextmanager
def _fetched(m: Path, repo: Path | str, sha: str, name: str, data_dir: Path | str, timeout: float) -> Iterator[None]:
    """Fetch `sha` into the incoming ref `name` and check it arrived whole. git can exit 0 and still leave the ref
    unset (a shallow repo), so the ref is read back. The ref keeps the commit for the body and is dropped after it."""
    incoming = f"{INCOMING}/{name}"

    def drop() -> None:
        drop_leftovers(m)  # a crash can leave the ref's lock, which also stops the delete below
        gitsafe.run_mirror(m, "update-ref", "-d", incoming)

    drop()  # a ref left by a crash would refuse the fetch as a non-fast-forward
    try:
        r = gitsafe.fetch_import(m, repo, sha, incoming, data_dir=data_dir, timeout=timeout)
        if (r.returncode != 0 or _value(m, incoming) != sha
                or gitsafe.run_mirror(m, "cat-file", "-t", refs=[sha]).stdout.strip() != "commit"):
            raise ImportRefused("import_failed")
        yield
    finally:
        drop()


@mirror.refusals(ImportRefused)
def import_main(data_dir: Path | str, pid: str, main_branch: str, *, repo_path: Path | str,
                timeout: float = TIMEOUT_S) -> str:
    """Bring the commit of the clone's `main_branch` into the mirror as the holding ref, and return its sha. When a
    sha is held already, it is returned and the clone is not read. A mirror that has a main is refused."""
    if not mirror._time_limit_ok(timeout):
        raise ImportRefused("bad_timeout")
    with mirror.opened(data_dir, pid, main_branch) as m:
        if _value(m, f"refs/heads/{main_branch}"):
            raise ImportRefused("main_set")
        held = _value(m, HOLDING)
        if held:
            return held
        with _clone_refusals(data_dir):
            sha = _claimed_head(repo_path, main_branch, data_dir, "no_branch")
            with _fetched(m, repo_path, sha, "main", data_dir, timeout):
                if gitsafe.run_mirror(m, "update-ref", HOLDING, sha, _NONE).returncode != 0:
                    raise ImportRefused("import_failed")
    return sha


def _check_descends(m: Path, old: str, main: str, sha: str) -> None:
    """`sha` may become the task ref: it contains `old` (the ref's value, "" when unset) and meets `main`."""
    if old:
        code = gitsafe.run_mirror(m, "merge-base", "--is-ancestor", old, sha).returncode
        if code != 0:
            raise ImportRefused("not_fast_forward" if code == 1 else "import_failed")
    code = gitsafe.run_mirror(m, "merge-base", main, sha).returncode
    if code != 0:
        raise ImportRefused("no_common_history" if code == 1 else "import_failed")


@mirror.refusals(ImportRefused)
def task_head(data_dir: Path | str, task_id: str, *, repo_path: Path | str) -> str:
    """The commit of the clone's `task/<task_id>` now. Takes no lock and does not touch the mirror."""
    if not isinstance(task_id, str) or not _TASK_ID.match(task_id):
        raise ImportRefused("bad_task_id")
    with _clone_refusals(data_dir):
        return _claimed_head(repo_path, f"task/{task_id}", data_dir, "no_task_branch")


@mirror.refusals(ImportRefused)
def import_task(data_dir: Path | str, pid: str, task_id: str, main_branch: str, *, repo_path: Path | str,
                sha: str | None = None, timeout: float = TIMEOUT_S) -> str:
    """Bring the commit of the clone's `task/<task_id>`, or the older one `sha` of it, into the mirror's `refs/heads/task/<task_id>`, and return its
    sha. Never forced: a commit that does not contain the mirror's current one is refused, as is one with no history in
    common with the mirror's main, and any task while the mirror has no main. A refusal leaves the ref as it was. So does a `sha` that the
    mirror's current commit contains: it is there already, and the clone is not read."""
    if not isinstance(task_id, str) or not _TASK_ID.match(task_id):
        raise ImportRefused("bad_task_id")
    if not mirror._time_limit_ok(timeout):
        raise ImportRefused("bad_timeout")
    if sha is not None and not _SHA.match(sha):
        raise ImportRefused("import_failed")
    branch = f"task/{task_id}"
    ref = f"refs/heads/{branch}"
    with mirror.opened(data_dir, pid, main_branch) as m:
        main = _value(m, f"refs/heads/{main_branch}")
        if not main:
            raise ImportRefused("no_main")
        old = _value(m, ref)
        if sha and old and gitsafe.run_mirror(m, "merge-base", "--is-ancestor", sha, old).returncode == 0:
            return sha
        with _clone_refusals(data_dir):
            sha = sha or _claimed_head(repo_path, branch, data_dir, "no_task_branch")
            with _fetched(m, repo_path, sha, task_id, data_dir, timeout):
                _check_descends(m, old, main, sha)
                if gitsafe.run_mirror(m, "update-ref", ref, sha, old or _NONE).returncode != 0:
                    raise ImportRefused("import_failed")
    return sha


PLAN_HELD = "refs/moshpit/"  # + `plan/<number>`: keeps the commit of a plan branch in the mirror


@mirror.refusals(ImportRefused)
def import_plan(data_dir: Path | str, pid: str, number: int, main_branch: str, *, repo_path: Path | str, sha: str,
                timeout: float = TIMEOUT_S) -> None:
    """Bring the commit `sha` of the clone into the mirror as `refs/moshpit/plan/<number>`. It must share history with
    the mirror's main. A later call with another `sha` moves the ref: what may reach the server is the push's rule."""
    name = branchname.plan_branch(number)
    if name is None:
        raise ImportRefused("bad_ref")
    if not mirror._time_limit_ok(timeout):
        raise ImportRefused("bad_timeout")
    if not _SHA.match(sha):
        raise ImportRefused("import_failed")
    ref = f"{PLAN_HELD}{name}"
    with mirror.opened(data_dir, pid, main_branch) as m:
        main = _value(m, f"refs/heads/{main_branch}")
        if not main:
            raise ImportRefused("no_main")
        old = _value(m, ref)
        with _clone_refusals(data_dir), _fetched(m, repo_path, sha, f"plan-{number}", data_dir, timeout):
            _check_descends(m, "", main, sha)
            if gitsafe.run_mirror(m, "update-ref", ref, sha, old or _NONE).returncode != 0:
                raise ImportRefused("import_failed")
