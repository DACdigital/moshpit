"""moshpit's own pictures in the review step: of the commit the reviewer is about to read, for a UI task of a project
with `task_evidence` on whose builder named pages. They are kept by flow/picture_store.py and hold nothing up: without
them the record says why.

Design note. flow/pictures.py is the boundary for what runs. Here: the commit is the task branch after the take-over,
the base is the one on the task, the commands are the accepted ones (commands.runnable), the pages are the builder's."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from moshpit import commands, db, stops
from moshpit.flow import evidence, hygiene, mobilecheck, picture_store, pictures
from moshpit.flow.gitio import branch_sha
from moshpit.runs.manager import deny_read

log = logging.getLogger(__name__)
Take = Callable[..., pictures.Taken]


def run(conn: Callable[[], AbstractContextManager], data_dir: Path | str, project: dict, task: dict, take: Take) -> None:
    """Take and keep the task's pictures, when it is to have any and none are kept of this commit. Blocking."""
    pid, tid = project["id"], task["id"]
    if task["status"] != "review" or not task.get("branch"):
        return
    if not (hygiene.task_evidence_on(project) and mobilecheck.is_frontend(task)):
        return
    url = mobilecheck.check_url(project["repo_path"])
    with conn() as c:
        if stops.killed(c, pid) or stops.work_stopped_at(c, pid, tid):  # a person's stop: nothing is started
            return
        pages = evidence.pages(c, project, task)
        if pages is None:
            return
        head = branch_sha(project["repo_path"], task["branch"])
        kept = picture_store.record(data_dir, pid, tid)
        if kept and kept.get("commit") == head and kept.get("ran"):
            return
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
    if refused:
        taken = pictures.Taken(head, reason=refused, ran=False)
    else:
        taken = take(project["repo_path"], base=task.get("base_commit"), commit=head, pages=pages, setup=setup,
                     command=command, url=url, app_hide=hidden)
    picture_store.save(data_dir, pid, tid, taken, db.now())
