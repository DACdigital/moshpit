"""Command line: `moshpit serve` and `moshpit init <repo>`."""

import argparse
import subprocess
import sys
from pathlib import Path

from moshpit import db
from moshpit.loader import LoadError
from moshpit.pathguard import FsError, check_dir
from moshpit.sync import ProjectExists, sync_project
from moshpit.template import NoBranch, TemplateError, init_branch, write_template

HOST = "127.0.0.1"  # local only, by design


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moshpit")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API on 127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--db", type=Path, default=None, help="SQLite file (default ~/.moshpit/moshpit.db)")
    i = sub.add_parser("init", help="write the default .moshpit/ template into a git repo")
    i.add_argument("repo", type=Path)
    i.add_argument("--name", default=None, help="project name (default: repo folder name)")
    i.add_argument("--db", type=Path, default=None)
    return p


def _env_poll_s() -> float:
    """Seat meter poll interval: MOSHPIT_METER_POLL_S, default 300."""
    import os
    try:
        v = float(os.environ.get("MOSHPIT_METER_POLL_S", "300"))
    except ValueError:
        return 300.0
    return v if v > 0 else 300.0


def _left(wrote: bool) -> None:
    """After a failure that follows the commit, say what init left behind."""
    if wrote:
        print("wrote and committed .moshpit/ but registration failed", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "serve":
        import uvicorn

        from moshpit.api import create_app

        uvicorn.run(create_app(args.db, lead_auto=True, meter_poll_s=_env_poll_s(), dispatch_auto=True), host=HOST, port=args.port)
        return 0
    repo = args.repo.expanduser().resolve()
    path = args.db or db.default_db_path()
    try:
        # the same guard and the same denied set as a registration over the API (pathguard.denied_dirs)
        check_dir(str(repo), None, db_path=path)
    except FsError as e:
        print(f"error: {e.message} ({e.code})", file=sys.stderr)
        return 1
    wrote = False
    try:
        if not (repo / ".moshpit").exists():
            branch = init_branch(repo)  # before anything is written or committed
            try:
                write_template(repo, args.name or repo.name, main_branch=branch)
            except subprocess.CalledProcessError:  # git add or git commit failed; the files are on disk
                print("error: .moshpit/ was written but not committed; commit it yourself, "
                      "or remove .moshpit/ and run init again", file=sys.stderr)
                return 1
            wrote = True
        db.init_db(path)
        conn = db.connect(path)
        pid = sync_project(conn, repo)
        if wrote:  # said only once the files are written, committed and registered
            print(f"wrote {repo / '.moshpit'}")
        print(f"project '{pid}' registered in {path}")
    except LoadError as e:
        _left(wrote)
        print("invalid .moshpit files:", *e.problems, sep="\n  ", file=sys.stderr)
        if any("is not a branch of this repository" in x for x in e.problems):
            print("set main_branch in .moshpit/project.yaml to your branch name, commit it, then run init again",
                  file=sys.stderr)
        return 2
    except NoBranch as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (TemplateError, ProjectExists) as e:
        _left(wrote)
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # a database error...; not KeyboardInterrupt or SystemExit
        _left(wrote)
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0
