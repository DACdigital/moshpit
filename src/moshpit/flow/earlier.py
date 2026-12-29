"""The merge check's runs of the acceptance tests of items already on main (acceptance.earlier_items), and whose fault
a scenario that does not pass is: the branch's when main passes it, nobody's branch when main fails it too or it could
not run. Main is run only after a failure; a main that passed is kept for its commit, item and command, a red one is
run again, so that a retry can find it green."""

import threading
import time
from collections.abc import Callable
from pathlib import Path

from moshpit.flow import acceptance
from moshpit.gates.errors import GateError
from moshpit.worktree import SetupFailed

LIMIT_S = 1800  # for all earlier items of one check together, the runs on main included
MAX_KEPT = 256
_on_main: dict[tuple, dict] = {}  # {(repo, main, item, command, viewports): {scenario id: outcome on main}}
_kept_guard = threading.Lock()


def _without(a: dict, named: list[str]) -> dict:
    """The run `a` without the scenarios `named`. A command that failed has passed for the others when they all pass and
    every failing test is one of a named scenario."""
    rest = [s for s in a["scenarios"] if s["id"] not in named]
    excused = a["stray"] == [] and any(s["id"] in named and s["outcome"] != "pass" for s in a["scenarios"])
    return a | {"scenarios": rest, "ok": all(s["outcome"] == "pass" for s in rest) and (a["ok"] or excused)}


def overlay(git: Callable, new: list[tuple[str, str]]) -> None:
    """Put the new acceptance tests of a changed scenario in place of the old ones, in a scratch checkout."""
    for item, commit in new:
        folder = f"tests/acceptance/{item}"
        r = git("rm", "-r", "-q", "--ignore-unmatch", "--", folder)
        if r.returncode == 0:
            r = git("ls-tree", "--name-only", commit, "--", folder)
            if r.returncode == 0 and r.stdout.strip():  # a commit git cannot read never counts as "no tests"
                r = git("checkout", "-q", commit, "--", folder)
        if r.returncode != 0:
            raise GateError(409, "GIT_FAILED", f"the new tests of {item} could not be put in place: {r.stderr.strip()[:300]}")


def run(project: dict, specs: list[dict], tree: Path, data_dir: Path | str, git: Callable, *, alone: str, main: str,
        task_id: str, timeout: int, limit: float,
        install: Callable[[], None] = lambda: None) -> dict:
    """Run `specs` in `tree` on `alone` (main with the branch) and, where one fails, on `main`. `git(*args, cwd=)` is
    the check's own git. Returns the keys broke, red, not_run, on_main, seconds and
    log_tail, or only error when git cannot give the tree back. `install` (the project's setup command) runs before
    each run, after the clean: a run whose setup fails did not happen. `broke`, `red` and `not_run` are [{item, scenarios}] of the scenarios that did not pass: main passes
    them, main does not pass them either, they could not run at all."""
    out: dict = {"broke": [], "red": [], "not_run": [], "on_main": [], "seconds": {}, "log_tail": ""}
    deadline = time.monotonic() + limit

    def reset(*steps: tuple) -> None:
        for step in steps:
            if git(*step, cwd=tree).returncode != 0:
                raise _Tree

    def unrun(spec: dict, why: str) -> dict:
        return {"ok": False, "exit_code": None, "stray": None, "log_tail": "",
                "scenarios": [{"id": s["id"], "outcome": "not-run", "message": why} for s in spec["scenarios"]]}

    def said(a: dict) -> dict[str, str]:
        """{scenario id: why} of a run that a failed setup stopped."""
        return {s["id"]: s["message"] for s in a["scenarios"] if s.get("message", "").startswith("not run: ")}

    def at(commit: str, spec: dict, *, bare: bool = False, new: tuple = ()) -> dict:
        """The run of one item on `commit` in a tree without anything an earlier command changed or left. Ignored files
        outside tests/ stay, as installed packages are such files, unless `bare`. When the time is used up, the runner
        stops it at once (no exit code)."""
        ignored = () if bare else ("--", "tests")
        reset(("reset", "-q", "--hard", commit), ("clean", "-qffd"), ("clean", "-qffdx", *ignored))
        if time.monotonic() < deadline:
            try:
                install()
            except SetupFailed as e:  # its output stays out: agents read this
                return unrun(spec, f"not run: {e.said}")
            # it ran the commit's own scripts: the files and the acceptance tests are the commit's again. Folders it
            # installed beside the item's stay; a file there, such as a conftest.py, would be read by the run
            reset(("reset", "-q", "--hard", commit),
                  ("clean", "-qffdx", "-e", "/tests/acceptance/*/", "--", "tests/acceptance"),
                  ("clean", "-qffdx", "--", f"tests/acceptance/{spec['item']}"))
        overlay(lambda *a: git(*a, cwd=tree), list(new))
        return acceptance.run(project, spec, tree, data_dir, task_id=task_id, commit=commit,
                              timeout=max(0, int(min(timeout, deadline - time.monotonic()))))

    def key(spec: dict) -> tuple:
        return (str(project["repo_path"]), main, spec["item"], tuple(spec["command"]), tuple(spec.get("viewports") or ()))

    def scored(m: dict) -> dict:
        return {s["id"]: s["outcome"] for s in m["scenarios"]} | {"": "pass" if m["ok"] else "fail"}

    failing = []  # (spec, its run on the branch, what main said or None)
    try:
        for spec in specs:
            item, began = spec["item"], time.monotonic()
            a = at(alone, spec)
            if named := spec.get("named"):  # a wanted change: their old tests are outdated, the others still judge
                a = _without(a, named)
            why = said(a)
            if a["exit_code"] is None:  # the time limit or no sandbox: nothing is known about the branch
                out["not_run"].append({"item": item, "scenarios": [
                    {"id": s["id"], "title": s.get("title", ""), "outcome": "not-run",
                     "message": why.get(s["id"], "the time limit or the sandbox stopped it")} for s in spec["scenarios"]]})
            elif not a["ok"]:
                with _kept_guard:
                    before, m = _on_main.get(key(spec)), None
                if before is None:
                    m = at(main, spec)
                    if m["exit_code"] is not None:
                        out["on_main"].append(item)
                        before = scored(m)
                failing.append((spec, a, before, m))
                out["log_tail"] += a["log_tail"]
            if spec.get("new") and spec["new_scenarios"]:  # the new tests: every scenario there is now must pass
                b = at(alone, spec | {"scenarios": spec["new_scenarios"]}, new=((item, spec["new"]),))
                if not b["ok"]:
                    titles = {s["id"]: s.get("title", "") for s in spec["new_scenarios"]}
                    bad = [s | {"title": titles[s["id"]], "message": "new test of the wanted change" + (
                        f" (test task {spec['writer']} writes it)" if spec.get("writer") else "") + f": {s['message']}"}
                           for s in b["scenarios"] if s["outcome"] != "pass"]
                    ran = [s for s in bad if s["outcome"] == "fail"]
                    if ran or not bad:
                        out["broke"].append({"item": item, "scenarios": ran})
                    if len(ran) < len(bad):
                        out["not_run"].append({"item": item, "scenarios": [s for s in bad if s not in ran]})
                    out["log_tail"] += b["log_tail"]
            out["seconds"][item] = round(time.monotonic() - began, 1) or 0.1
        # After all of the above: a bare run takes the installed files away. Red only when also red without what the
        # branch's run left in ignored files, so a pass in either run is a pass of main.
        for spec, a, before, m in failing:
            item, began = spec["item"], time.monotonic()
            why = said(m) if m is not None else {}
            if m is not None and before is not None and not m["ok"]:
                clean = at(main, spec, bare=True)
                why = said(clean)
                before = None if clean["exit_code"] is None else before | {
                    k: v for k, v in scored(clean).items() if v == "pass"}
                out["seconds"][item] = round(out["seconds"][item] + time.monotonic() - began, 1)
            if m is not None and before is not None and before[""] == "pass":
                with _kept_guard:
                    if len(_on_main) >= MAX_KEPT:
                        _on_main.pop(next(iter(_on_main)))
                    _on_main[key(spec)] = before
            titles = {s["id"]: s.get("title", "") for s in spec["scenarios"]}
            failed = [s | {"title": titles[s["id"]]} for s in a["scenarios"] if s["outcome"] != "pass"]
            if before is None:  # main could not be run: whose fault it is stays unknown
                on_main = [s | {"message": f"on main {why[s['id']]}"} if s["id"] in why else s for s in failed]
                out["not_run"].append({"item": item, "scenarios": on_main})
                continue
            broke = [s for s in failed if before.get(s["id"]) == "pass"]
            red = [s for s in failed if before.get(s["id"]) != "pass"]
            # every scenario passed and the command failed all the same: no scenario to name, no pass either
            if broke or not failed and before[""] == "pass":
                out["broke"].append({"item": item, "scenarios": broke})
            if red or not failed and before[""] != "pass":
                out["red"].append({"item": item, "scenarios": red})
    except _Tree:
        return {"error": "git could not put the check's tree back to the commit under test"}
    return out


class _Tree(Exception):
    """git could not give the scratch tree back."""
