"""moshpit's own pictures of a UI change, drawn from one commit of the builder's and nothing else.

moshpit checks out with a git dir of its own, beside the checkout, that reads the project's objects: setup and the app
see the checkout only, so nothing they write is a git setting that moshpit's git would follow. The checkout starts on the
task's recorded base commit, the accepted setup command runs there, then it moves to the builder's commit. Setup has the
network, so it never runs the builder's code. The app and the browser get a new pair of boxes (flow/browser.py) with no
network, and the project folder is hidden from setup, the app and the browser: nothing the builder left there uncommitted
can reach a picture.

Design note. Inputs: the commit (the builder: what is run and drawn; boundary: the pair of boxes), the pages (the
builder: paths of the app only), the base commit, the commands and the address (moshpit's records and the accepted
text). Out of scope: a page that draws something false about itself."""

import logging
import re
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from moshpit import gitsafe, sandbox
from moshpit.flow import browser
from moshpit.flow.deps import is_dep_file
from moshpit.gates.errors import GateError
from moshpit.privacy import safe_text
from moshpit.safe_read import rmtree_under
from moshpit.worktree import WorktreeError, WorktreeManager

log = logging.getLogger(__name__)
STOPPED = "it was stopped, or the time for pictures ran out"
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True)
class Shot:
    page: str  # as asked
    reached: str  # where the page ended, without what a query held
    size: str  # "phone" or "desktop"
    png: bytes


@dataclass
class Taken:
    commit: str
    shots: list[Shot] = field(default_factory=list)
    reason: str | None = None  # why there is no picture, or not every one; moshpit's words and the asked page
    old_packages: bool = False  # the commit changes a dependency file; the packages are from the base commit


def take(repo: Path | str, *, base: str | None, commit: str, pages: Sequence[str], setup: list[str] | None,
         command: list[str], url: str, app_hide: Sequence[Path | str], chrome: str | None = None,
         start: Callable[..., browser.Browser] = browser.Browser.start,
         stop: threading.Event | None = None) -> Taken:
    """Pictures of `pages` of the app of `commit`. `setup` and `command` must be the accepted ones (commands.runnable),
    `base` the one moshpit wrote on the task before its builder started, `app_hide` what the app must not read besides
    the project. Once `stop` is set the setup command is killed and no app or page is started; a step of the browser
    that runs then ends first. Never raises for what the commit or a command does: the reason is in the result. Blocking."""
    taken = Taken(commit)
    stop = stop or threading.Event()
    if not all(COMMIT.fullmatch(c or "") for c in (base, commit)):  # a name can be moved by who writes the refs
        taken.reason = "there is no recorded commit"
        return taken
    if not pages:
        taken.reason = "no page was named"
        return taken
    repo = Path(repo).resolve()
    folder = Path(tempfile.mkdtemp(prefix="moshpit-picture-")).resolve()
    checkout = folder / "checkout"
    ended = True

    def git(*args: str) -> bool:
        return gitsafe.run_new(folder / "git", *args, work_tree=checkout).returncode == 0

    try:
        checkout.mkdir()
        objects = gitsafe.registered_gitdir(repo) / "objects"
        hashes = "sha256" if len(str(base)) == 64 else "sha1"
        made = git("init", "-q", "--template=", f"--object-format={hashes}")
        if made:
            (folder / "git" / "objects" / "info" / "alternates").write_text(f"{objects}\n")
        if not (made and git(*gitsafe.NO_LFS_FILTER, "checkout", "-q", "--detach", str(base))):
            taken.reason = "the commit could not be checked out"
            return taken
        try:
            with sandbox.stoppable(stop):
                WorktreeManager(repo, setup=setup).run_setup(checkout, hide=[repo])  # a folder of the project on PATH is shown to it else
        except WorktreeError as e:
            log.warning("pictures: %s", e)
            taken.reason = STOPPED if stop.is_set() else "the setup command failed"  # its output is for no agent
            return taken
        # --force: a file the commit tracks replaces one that setup made
        if not git(*gitsafe.NO_LFS_FILTER, "checkout", "-q", "--detach", "--force", commit):
            taken.reason = "the commit could not be checked out"
            return taken
        changed = gitsafe.run_new(folder / "git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{commit}",
                                  work_tree=checkout, errors="replace")  # a file name need not be UTF-8
        if changed.returncode != 0:  # no history in common
            taken.reason = "the pictures could not be taken"
            return taken
        taken.old_packages = any(is_dep_file(f) for f in changed.stdout.split("\0") if f)
        ended = _draw(taken, repo, checkout, pages, command, url, app_hide, chrome, start, stop)
    except (OSError, ValueError, GateError) as e:  # git, the folder or the sandbox
        log.warning("pictures: %s", e)
        taken.reason = "the pictures could not be taken"
    finally:
        if ended:  # else something may still write there: it stays
            rmtree_under(folder.parent, (), folder.name)  # also what was left without write rights
            if folder.exists():
                log.warning("pictures: %s could not be removed", folder)
    return taken


def _draw(taken: Taken, repo: Path, checkout: Path, pages: Sequence[str], command: list[str], url: str,
          app_hide: Sequence[Path | str], chrome: str | None, start: Callable[..., browser.Browser],
          stop: threading.Event) -> bool:
    """A new session for the pages; after a page that failed, another one: the app or the browser may be broken then.
    True once every session has ended."""
    session, failed = None, []
    try:
        for page in pages:
            if stop.is_set():
                failed.append(STOPPED)
                break
            slashes = len(page) - len(page.lstrip("/"))  # kept: a path alone would be hidden as a file path
            said = page[:slashes] + safe_text(page[slashes:], secrets=True)  # it is stored, and the reviewer reads it
            said = said.encode("utf-8", "replace").decode()[:browser.MAX_URL]  # half a character cannot be stored
            if session is None:
                try:
                    session = start(command, url, cwd=checkout, app_hide=[*app_hide, repo],
                                                    repo=repo, chrome=chrome)
                except browser.BrowserError as e:  # no app or no browser: the other pages would fail the same way
                    failed.append(e.reason)
                    return e.still_running is None or e.still_running.close()
            try:
                reached = session.open(page)  # refuses a page that ended outside the app
                taken.shots += [Shot(said, reached, size, session.picture(size)) for size in browser.SIZES]
            except (browser.Refused, browser.BrowserError) as e:
                failed.append(f"{said}: {e.reason}")
                if not session.close():
                    return False
                session = None
        return session is None or session.close()
    finally:
        taken.reason = "; ".join(failed) or None
        if session is not None:
            session.close()  # a second close is nothing; this one is for an error no handler took
