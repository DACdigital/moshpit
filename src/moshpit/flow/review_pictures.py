"""moshpit's own pictures in the review step: of the commit the reviewer is about to read, for a UI task of a project
with `task_evidence` on whose builder named pages. They are kept by flow/picture_store.py and hold nothing up: without
them the record says why.

Design note. flow/pictures.py is the boundary for what runs. Here: the commit is the task branch after the take-over,
the base is the one on the task, the commands are the accepted ones (commands.runnable), the pages are the builder's."""

import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from moshpit import commands, db, stops
from moshpit.flow import evidence, hygiene, mobilecheck, picture_store, pictures
from moshpit.flow.gitio import branch_sha
from moshpit.runs.manager import deny_read

WATCH_S = 0.5  # how often a stop is looked for while pictures are taken
Take = Callable[..., pictures.Taken]


@dataclass(frozen=True)
class Plan:
    """The pictures a task is to get: of `head`, made from `inputs`; `refused` says why nothing can run."""

    project: dict
    task: dict
    head: str
    inputs: dict
    refused: str | None
    hidden: tuple[str, ...]


def plan(conn: Callable[[], AbstractContextManager], data_dir: Path | str, project: dict, task: dict) -> Plan | None:
    """What to take. None when the task is to have no pictures, or those kept are of this commit and these inputs. A
    result without any picture is tried again."""
    pid, tid = project["id"], task["id"]
    if task["status"] != "review" or not task.get("branch"):
        return None
    if not (hygiene.task_evidence_on(project) and mobilecheck.is_frontend(task)):
        return None
    url = mobilecheck.check_url(project["repo_path"])
    with conn() as c:
        pages = evidence.pages(c, project, task)
        if pages is None:
            return None
        refused, command, setup = None, None, None
        try:
            setup = commands.runnable(c, pid, "setup")
            command = commands.runnable(c, pid, "mobile_start")
        except commands.CommandError as e:
            refused = e.message
        hidden = deny_read(c, project, data_dir)
    if not refused and not command:
        refused = "no start command is accepted"
    elif not refused and not url:
        refused = "the project file names no mobile_check url"
    head = branch_sha(project["repo_path"], task["branch"])
    inputs = {"base": task.get("base_commit"), "pages": pages, "setup": setup, "command": command, "url": url}
    kept = picture_store.record(data_dir, pid, tid)
    if kept and kept["shots"] and kept.get("commit") == head and kept.get("inputs") == inputs:
        return None
    return Plan(project, task, head, inputs, refused, hidden)


def run(conn: Callable[[], AbstractContextManager], data_dir: Path | str, want: Plan, take: Take,
        stop: threading.Event, *, person: bool) -> None:
    """Take and keep the pictures. A person's stop sets `stop`, also one made while they are taken; a person's own start
    is not held by the stops that were there before it. Blocking."""
    pid, tid = want.project["id"], want.task["id"]
    with conn() as c:
        before = stops.work_held(c, pid, tid)

    def held() -> bool:
        with conn() as c:
            now = stops.work_held(c, pid, tid)
        return any(now) and not (person and now == before)

    if held():  # nothing is started
        return
    if want.refused:
        picture_store.save(data_dir, pid, tid, pictures.Taken(want.head, reason=want.refused), db.now())
        return
    done = threading.Event()

    def watch() -> None:
        while not done.wait(WATCH_S):
            if held():
                stop.set()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        given = want.inputs
        taken = take(want.project["repo_path"], base=given["base"], commit=want.head, pages=given["pages"],
                     setup=given["setup"], command=given["command"], url=given["url"], app_hide=want.hidden, stop=stop)
    finally:
        done.set()
        watcher.join()
    # a run that was cut short is never taken for the pictures of these inputs
    picture_store.save(data_dir, pid, tid, taken, db.now(), None if stop.is_set() else want.inputs)
