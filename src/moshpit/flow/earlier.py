"""The merge check's runs of the acceptance tests of items already on main (acceptance.earlier_items), and whose fault
a scenario that does not pass is: the branch's when main passes it, nobody's branch when main fails it too or it could
not run. Main is run only after a failure; a main that passed is kept for its commit, item and command, a red one is
run again, so that a retry can find it green."""

import threading
import time
from pathlib import Path

from moshpit.flow import acceptance

LIMIT_S = 1800  # for all earlier items of one check together, the runs on main included
MAX_KEPT = 256
_on_main: dict[tuple, dict] = {}  # {(repo, main, item, command, viewports): {scenario id: outcome on main}}
_kept_guard = threading.Lock()


def run(project: dict, specs: list[dict], tree: Path, data_dir: Path | str, git, *, alone: str, main: str,
        task_id: str, timeout: int, limit: float) -> dict:
    """Run `specs` in `tree` on `alone` (main with the branch) and, where one fails, on `main`. `git(*args, cwd=)` is
    the check's own git. Returns {broke, red, not_run, on_main, seconds, log_tail}, or {error} when git cannot give
    the tree back. `broke`, `red` and `not_run` are [{item, scenarios}] of the scenarios that did not pass: main passes
    them, main does not pass them either, they could not run at all."""
    out: dict = {"broke": [], "red": [], "not_run": [], "on_main": [], "seconds": {}, "log_tail": ""}
    deadline = time.monotonic() + limit

    def at(commit: str, spec: dict) -> dict | None:
        """The run of one item on `commit` in a tree without anything an earlier command changed or left. None: the
        time is used up."""
        left = deadline - time.monotonic()
        if left < 1:
            return None
        for args in (("reset", "-q", "--hard", commit), ("clean", "-qffd"), ("clean", "-qffdx", "--", "tests")):
            r = git(*args, cwd=tree)
            if r.returncode != 0:
                raise _Tree(r.stdout + r.stderr)
        return acceptance.run(project, spec, tree, data_dir, task_id=task_id, commit=commit,
                              timeout=int(min(timeout, left)))

    try:
        for spec in specs:
            item, began = spec["item"], time.monotonic()
            titles = {s["id"]: s.get("title", "") for s in spec["scenarios"]}
            a = at(alone, spec)
            if a is None or a["exit_code"] is None:  # the time limit or no sandbox: nothing is known about the branch
                out["not_run"].append({"item": item, "scenarios": [
                    {"id": i, "title": t, "outcome": "not-run", "message": "the time limit or the sandbox stopped it"}
                    for i, t in titles.items()]})
            elif not a["ok"]:
                key = (str(project["repo_path"]), main, item, tuple(spec["command"]), tuple(spec.get("viewports") or ()))
                with _kept_guard:
                    before = _on_main.get(key)
                if before is None:
                    m = at(main, spec)
                    if m is not None and m["exit_code"] is not None:
                        out["on_main"].append(item)
                        before = {s["id"]: s["outcome"] for s in m["scenarios"]} | {"": "pass" if m["ok"] else "fail"}
                        with _kept_guard:
                            if m["ok"] and len(_on_main) >= MAX_KEPT:
                                _on_main.pop(next(iter(_on_main)))
                            if m["ok"]:
                                _on_main[key] = before
                failed = [s | {"title": titles[s["id"]]} for s in a["scenarios"] if s["outcome"] != "pass"]
                if before is None:  # main could not be run: whose fault it is stays unknown
                    out["not_run"].append({"item": item, "scenarios": failed})
                else:
                    broke = [s for s in failed if before.get(s["id"]) == "pass"]
                    red = [s for s in failed if before.get(s["id"]) != "pass"]
                    # every scenario passed and the command failed all the same: no scenario to name, no pass either
                    if broke or not failed and before[""] == "pass":
                        out["broke"].append({"item": item, "scenarios": broke})
                    if red or not failed and before[""] != "pass":
                        out["red"].append({"item": item, "scenarios": red})
                out["log_tail"] += a["log_tail"]
            out["seconds"][item] = round(time.monotonic() - began, 1) or 0.1
    except _Tree as e:
        return {"error": str(e)}
    return out


class _Tree(Exception):
    """git could not give the scratch tree back."""
