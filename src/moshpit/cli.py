"""Command line: `moshpit serve`, `moshpit init <repo>` and `moshpit mirror trust-host <project id>`."""

import argparse
import sqlite3
import sys
from pathlib import Path

import moshpit
from moshpit import db
from moshpit.loader import LoadError
from moshpit.pathguard import FsError, check_dir
from moshpit.sync import ProjectExists, sync_project
from moshpit.template import CommitFailed, NoBranch, TemplateError, init_branch, write_template

HOST = "127.0.0.1"  # local only, by design


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moshpit")
    p.add_argument("--version", action="version", version=f"moshpit {moshpit.__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API on 127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--db", type=Path, default=None, help="SQLite file (default ~/.moshpit/moshpit.db)")
    i = sub.add_parser("init", help="write the default .moshpit/ template into a git repo")
    i.add_argument("repo", type=Path)
    i.add_argument("--name", default=None, help="project name (default: repo folder name)")
    i.add_argument("--db", type=Path, default=None)
    m = sub.add_parser("mirror", help="the push mirror of a project").add_subparsers(dest="mirror_cmd", required=True)
    t = m.add_parser("trust-host", help="pin the forge's ssh host key, after you compare its fingerprint")
    t.add_argument("project_id")
    t.add_argument("--db", type=Path, default=None)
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


_ALIAS_NOTE = ("push.remote must name the real host: moshpit's ssh reads no ssh config, so a Host alias from "
               "~/.ssh/config does not work")


def _ask(prompt: str) -> str:
    """One answer from the terminal; "" (never a yes) when it is closed or interrupted."""
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _no(text: str) -> int:
    print(f"error: {text}", file=sys.stderr)
    return 1


def _trust_host(pid: str, db_path: Path) -> int:
    """Pin the host key of the project's push.remote. Needs a terminal: the person pastes the fingerprint the forge
    publishes, and a second time when another key is already pinned. No API route and no agent tool does this."""
    from moshpit import audit, mirror, mirror_remote
    from moshpit.integrations import config

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _no("trust-host needs a terminal: a person has to compare the fingerprint")
    if not db_path.is_file():
        return _no("no moshpit database there (see --db)")
    conn = db.connect(db_path)
    try:
        data = config.data_dir_of(conn)
        if data is None or not conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
            return _no("no such project")
        cfg = config.section(data, pid, "push")
        remote = cfg.get("remote") if cfg else None
        if not remote:
            return _no(f"the project has no push.remote in {config.FILE}")
        try:
            host, port = mirror_remote.remote_host(remote)
        except mirror.MirrorUnavailable:
            return _no(f"push.remote must be ssh://user@host/path or user@host:path; {_ALIAS_NOTE}")
        try:
            line = mirror_remote.scan_host_key(host, port)
            fingerprint = mirror_remote.host_key_fingerprint(line)
        except mirror.MirrorUnavailable:
            return _no(f"no host key came back from {host} port {port}. Check the network; {_ALIAS_NOTE}")
        print(f"host: {host} port {port}")
        print(f"key: {line.split(' ')[1]} {fingerprint}")
        print("Compare it with the fingerprint your forge publishes (its documentation or settings page).")
        if _ask("Paste the published fingerprint (SHA256:...): ") != fingerprint:
            return _no("the fingerprint does not match; nothing was changed")
        old = mirror_remote.pinned_host_key(data, pid)
        if old is not None and old[1] != fingerprint:
            print("WARNING: a different host key is already pinned for this project.")
            print(f"old: {old[0]} {old[1]}" if old[1] else "old: the pinned file cannot be read")
            print(f"new: {line.split(' ')[0]} {fingerprint}")
            if _ask("To replace it, paste the new published fingerprint again: ") != fingerprint:
                return _no("the pinned key was kept")
        db.begin_write(conn)  # the audit row and the file: a failed write leaves no row
        audit.record(conn, pid, "mirror trust-host", "project", pid, {"fingerprint": fingerprint})
        mirror_remote.trust_host(data, pid, line, confirmed_fingerprint=fingerprint)
        conn.commit()
        print("host key pinned")
        return 0
    except config.ConfigError:
        return _no(f"{config.FILE} cannot be read")
    except mirror.MirrorUnavailable as e:
        return _no(mirror.MESSAGES[e.category])
    except sqlite3.Error:  # its text can name the file
        return _no("the moshpit database cannot be read or written")
    except KeyboardInterrupt:  # Ctrl-C outside a prompt, before or after the write: no traceback
        return _no("stopped; run the command again to check")
    finally:
        conn.close()  # rolls back an open transaction


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "mirror":
        return _trust_host(args.project_id, args.db or db.default_db_path())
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
            except CommitFailed as e:  # git add or git commit failed; the files are on disk
                print(f"error: {e}", file=sys.stderr)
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
