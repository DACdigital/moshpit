"""Command line: `moshpit serve`, `moshpit phone`, `moshpit init <repo>` and `moshpit mirror trust-host|setup|confirm-main`."""

import argparse
import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import moshpit
from moshpit import db, neutral, unsigned
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError
from moshpit.pathguard import FsError, check_dir
from moshpit.sync import ProjectExists, check_id_free, sync_project
from moshpit.template import (CommitFailed, NoBranch, TemplateError, check_committed, init_branch, slugify,
                                  write_template)

if TYPE_CHECKING:
    from moshpit.mirror_setup import Outcome

HOST = "127.0.0.1"  # local only, by design; `--phone` adds one address, which needs a sign-in


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moshpit")
    p.add_argument("--version", action="version", version=f"moshpit {moshpit.__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API on 127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--phone", nargs="?", const="", default=None, metavar="ADDRESS",
                   help="phones on your home network can sign in, on this address (default: this computer's own there)")
    s.add_argument("--db", type=Path, default=None, help="SQLite file (default ~/.moshpit/moshpit.db)")
    h = sub.add_parser("phone", help="print a link and QR code that sign a phone in (needs `serve --phone`)")
    h.add_argument("--db", type=Path, default=None)
    i = sub.add_parser("init", help="write the default .moshpit/ template into a git repo")
    i.add_argument("repo", type=Path)
    i.add_argument("--name", default=None, help="project name (default: repo folder name)")
    i.add_argument("--db", type=Path, default=None)
    m = sub.add_parser("mirror", help="the push mirror of a project").add_subparsers(dest="mirror_cmd", required=True)
    t = m.add_parser("trust-host", help="pin the forge's ssh host key, after you compare its fingerprint")
    t.add_argument("project_id")
    t.add_argument("--db", type=Path, default=None)
    u = m.add_parser("setup", help="make the project's mirror and give it its main branch")
    u.add_argument("project_id")
    u.add_argument("--db", type=Path, default=None)
    c = m.add_parser("confirm-main", help="take the sha that `setup` showed as the mirror's main")
    c.add_argument("project_id")
    c.add_argument("sha")
    c.add_argument("--db", type=Path, default=None)
    return p


def _env_poll_s() -> float:
    """Seat meter poll interval: MOSHPIT_METER_POLL_S, default 300."""
    import math
    import os
    try:
        v = float(os.environ.get("MOSHPIT_METER_POLL_S", "300"))
    except ValueError:
        return 300.0
    return v if math.isfinite(v) and v > 0 else 300.0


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
        if unsigned.waits(conn, pid):
            return _no(unsigned.MESSAGE)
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
        return _no(e.message)
    except sqlite3.Error:  # its text can name the file
        return _no("the moshpit database cannot be read or written")
    except KeyboardInterrupt:  # Ctrl-C outside a prompt, before or after the write: no traceback
        return _no("stopped; run the command again to check")
    finally:
        conn.close()  # rolls back an open transaction


def _printable(text: str) -> str:
    """A commit subject is an agent's text: no character of it may steer the terminal a person decides at."""
    return "".join(c if c.isprintable() else "?" for c in text)[:100]


def _commits(n: int) -> str:
    return f"{n} commit" if n == 1 else f"{n} commits"


# What a push of a task branch sends besides the task's own work: the person who sets the mirror up must know it.
_ALSO_SENT = ("In autonomous mode moshpit pushes task branches by default (push.task_branches: false turns it off).\n"
              "A task branch also carries moshpit's plan files and earlier approved tasks that the forge's main lacks.")


def _show(pid: str, got: "Outcome", has_forge: bool) -> None:
    if got.state == "ready":
        print("the mirror is already set up")
    elif got.state == "set":
        print(f"main is set to {got.sha}, the forge's main: nothing local is missing from it")
    else:
        base = "the forge's main lacks" if has_forge else "(no push.remote: there is no forge to compare with)"
        print(f"not set yet. The commit that waits is {got.sha}; {_commits(got.total)} {base}:")
        for sha, subject in got.ahead:
            print(f"  {sha[:12]}  {_printable(subject)}")
        if got.total > len(got.ahead):
            print(f"  ... {got.total - len(got.ahead)} older commits are not listed")
        print("Confirm only if you know these commits. Then run:")
        print(f"  moshpit mirror confirm-main {pid} {got.sha}")


def _mirror(pid: str, db_path: Path, confirm: str | None) -> int:
    """`setup` (confirm None) and `confirm-main`. Confirming needs a terminal; no API route or agent tool does it."""
    from moshpit import mirror, mirror_remote, mirror_setup
    from moshpit.integrations import config

    if confirm is not None and not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _no("confirm-main needs a terminal: a person has to decide this")
    if not db_path.is_file():
        return _no("no moshpit database there (see --db)")
    trust = f"run `moshpit mirror trust-host {pid}`"
    conn = None
    try:
        conn = db.connect(db_path)
        data = config.data_dir_of(conn)
        row = conn.execute("SELECT repo_path, main_branch FROM project WHERE id = ?", (pid,)).fetchone()
        if data is None or row is None:
            return _no("no such project")
        if unsigned.waits(conn, pid):
            return _no(unsigned.MESSAGE)
        if confirm is not None:
            mirror_setup.confirm_main(conn, data, pid, row["main_branch"], confirm)
            print(f"main is set to {confirm}")
            return 0
        cfg = config.section(data, pid, "push") or {}
        remote, key = cfg.get("remote"), None
        if remote:
            try:
                mirror_remote.remote_host(remote)
            except mirror.MirrorUnavailable:
                return _no(f"push.remote must be ssh://user@host/path or user@host:path; {_ALIAS_NOTE}")
            if not cfg.get("key"):
                return _no(f"the project has no push.key in {config.FILE}")
            try:
                key = Path(str(cfg["key"])).expanduser()
            except (RuntimeError, ValueError):  # a user that does not exist, or a NUL byte after `~`
                return _no(mirror.MESSAGES["bad_key"])
        got = mirror_setup.setup(conn, data, pid, row["main_branch"], repo_path=row["repo_path"], remote=remote,
                                 key=key)
        _show(pid, got, bool(remote))
        if remote:
            print(_ALSO_SENT)
        if got.unfetched:
            hint = f"; {trust}" if got.unfetched == "host_key" else ""
            return _no("the mirror is already set up and stays as before, but the server's main could not be fetched: "
                       f"{mirror.MESSAGES[got.unfetched]}{hint}")
        return 0
    except config.ConfigError:
        return _no(f"{config.FILE} cannot be read")
    except mirror_remote.RemoteUnavailable as e:
        if e.category == "host_key":
            return _no(f"the forge host key is not confirmed, nothing was set: {trust}")
        if e.category in ("remote_failed", "no_server_main"):
            return _no("the forge's main branch could not be fetched, nothing was set. Check the network, the deploy "
                       f"key, that the forge has the branch, and that {_ALIAS_NOTE}; {trust} if the host key is not "
                       "confirmed or has changed")
        return _no(e.message)
    except mirror.MirrorUnavailable as e:
        hint = f": run `moshpit mirror setup {pid}`" if e.category == "not_waiting" else ""
        return _no(f"{mirror.MESSAGES[e.category]}{hint}")
    except sqlite3.Error:  # its text can name the file
        return _no("the moshpit database cannot be read or written")
    except KeyboardInterrupt:  # setup can take minutes: no traceback with host paths
        return _no("stopped; run the command again to check")
    finally:
        if conn is not None:
            conn.close()  # rolls back an open transaction


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    neutral.use(Path(args.db or db.default_db_path()).parent)  # before any host program: it starts in the data dir
    if args.cmd == "mirror":
        path = args.db or db.default_db_path()
        if args.mirror_cmd == "trust-host":
            return _trust_host(args.project_id, path)
        return _mirror(args.project_id, path, args.sha if args.mirror_cmd == "confirm-main" else None)
    if args.cmd == "phone":
        from moshpit import phone_serve

        try:
            phone_serve.show_link(args.db or db.default_db_path())
        except phone_serve.PhoneServeError as e:
            return _no(e.message)
        except sqlite3.Error:  # its text can name the file
            return _no("the moshpit database cannot be read")
        return 0
    if args.cmd == "serve":
        import os

        import uvicorn

        from moshpit import phone_serve
        from moshpit.api import create_app, default_ui_dist
        from moshpit.sandbox import SETUP_PORTS

        if args.port in SETUP_PORTS:  # setup commands may connect there: moshpit must not listen on it
            print(f"error: moshpit cannot serve on port {args.port}: setup commands can reach it", file=sys.stderr)
            return 1
        try:
            address = None if args.phone is None else phone_serve.choose(args.phone)
        except phone_serve.PhoneServeError as e:
            return _no(e.message)

        app = create_app(args.db, lead_auto=True, meter_poll_s=_env_poll_s(), dispatch_auto=True)
        if not ((dist := default_ui_dist()) / "index.html").is_file():  # the same look as create_app's: no web pages
            how = ("MOSHPIT_UI_DIST names this folder: put a built UI there or unset it, then start moshpit again"
                   if os.environ.get("MOSHPIT_UI_DIST") else
                   "The UI is not built: in the moshpit folder run (cd ui && npm install && npm run build), "
                   "then reload the page")
            print(f"No web pages: {dist} has no index.html. {how}.", file=sys.stderr)
        if address is None:
            uvicorn.run(app, host=HOST, port=args.port, proxy_headers=False)  # see phone_serve.serve
            return 0
        try:
            phone_serve.serve(app, args.port, address)
        except phone_serve.PhoneServeError as e:
            return _no(e.message)
        return 0
    repo = args.repo.expanduser().resolve()
    path = args.db or db.default_db_path()
    try:
        # the same guard and the same denied set as a registration over the API (pathguard.denied_dirs)
        check_dir(str(repo), None, db_path=path)
    except FsError as e:
        print(f"error: {e.message} ({e.code})", file=sys.stderr)
        return 1
    from moshpit.flow import discovery

    wrote = False
    try:
        if path.exists():
            db.init_db(path)
            with contextlib.closing(db.connect(path)) as c:
                if unsigned.folder_waits(c, str(repo)):  # before anything is written into the folder
                    return _no(unsigned.MESSAGE)
        if not (repo / ".moshpit").exists():
            branch = init_branch(repo)  # before anything is written or committed
            name = args.name or repo.name
            if path.exists():  # a refusal creates no database
                db.init_db(path)
                # before the seat of this id is read, or anything is committed with it
                check_id_free(db.connect(path), slugify(name), repo)
            try:
                import os

                from moshpit.privacy import neutral_actor

                owner = discovery.decision_owner(path.expanduser().parent, slugify(name),
                                                 neutral_actor(os.environ.get("MOSHPIT_ACTOR")))
                write_template(repo, name, main_branch=branch, brief=discovery.brief_with_owner(owner))
            except CommitFailed as e:  # git add or git commit failed; the files are on disk
                print(f"error: {e}", file=sys.stderr)
                return 1
            wrote = True
        db.init_db(path)
        conn = db.connect(path)
        # a definition written just now is on the main branch; one that was there has to be
        pid = sync_project(conn, repo) if wrote else sync_project(conn, repo, check=check_committed)
        discovery.note_decision_owner(conn, pid, repo)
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
    except (CommitFailed, TemplateError, ProjectExists, GateError) as e:
        _left(wrote)
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # a database error...; not KeyboardInterrupt or SystemExit
        _left(wrote)
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0
