"""Command line: `moshpit serve` and `moshpit init <repo>`."""

import argparse
import sys
from pathlib import Path

from moshpit import db
from moshpit.loader import LoadError
from moshpit.pathguard import FsError, check_dir
from moshpit.safe_read import read_text_safe
from moshpit.sync import ProjectExists, sync_project
from moshpit.template import TemplateError, write_template

HOST = "127.0.0.1"  # local only, by design


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moshpit")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the API on 127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--db", type=Path, default=None, help="SQLite file (default ~/.moshpit/moshpit.db)")
    lg = sub.add_parser("login", help="print a new one-time login URL for the running server (terminal only)")
    lg.add_argument("--port", type=int, default=8765)
    lg.add_argument("--db", type=Path, default=None)
    i = sub.add_parser("init", help="write the default .moshpit/ template into a git repo")
    i.add_argument("repo", type=Path)
    i.add_argument("--name", default=None, help="project name (default: repo folder name)")
    i.add_argument("--db", type=Path, default=None)
    return p


def _terminal():
    """A stream that is a terminal: stderr, else stdout, else the controlling tty. Else stderr (not a terminal)."""
    for s in (sys.stderr, sys.stdout):
        if s.isatty():
            return s
    try:
        return open("/dev/tty", "w")  # noqa: SIM115  (kept open for the life of the process)
    except OSError:
        return sys.stderr


def print_login_url(app, base: str, stream) -> bool:
    """Print a one-time login URL to `stream` if it is a terminal. A file or a pipe may end up in a log, so it gets no
    URL, only how to ask for one. Returns whether the URL was printed."""
    if not stream.isatty():
        stream.write("moshpit: no terminal here, so no login URL is printed. Run `moshpit login` in a terminal.\n")
        stream.flush()
        return False
    url = app.state.session.new_login_url(base)
    stream.write(f"moshpit: open this URL in your browser to sign in (works once, for 10 minutes):\n  {url}\n"
                 "moshpit: `moshpit login` prints a new one.\n")
    stream.flush()
    return True


def login(port: int, db_path: Path | None) -> int:
    """`moshpit login`: ask the running server for a new one-time login URL and print it to the terminal. The request
    is signed with the session token file, which only the operator can read."""
    import json
    import urllib.request

    stream = _terminal()
    if not stream.isatty():
        print("error: `moshpit login` needs a terminal", file=sys.stderr)
        return 1
    try:
        token = read_text_safe((db_path or db.default_db_path()).parent / "session.token", max_bytes=4096).strip()
    except (OSError, ValueError) as e:
        print(f"error: cannot read the session token file: {type(e).__name__}", file=sys.stderr)
        return 1
    req = urllib.request.Request(f"http://{HOST}:{port}/v1/session/login-url", data=b"{}", method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            url = json.loads(r.read())["url"]
    except (OSError, ValueError, KeyError) as e:
        print(f"error: cannot get a login URL from the server on port {port}: {e}", file=sys.stderr)
        return 1
    stream.write(f"{url}\n")
    stream.flush()
    return 0


def _env_poll_s() -> float:
    """Seat meter poll interval: MOSHPIT_METER_POLL_S, default 300."""
    import os
    try:
        v = float(os.environ.get("MOSHPIT_METER_POLL_S", "300"))
    except ValueError:
        return 300.0
    return v if v > 0 else 300.0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "serve":
        import uvicorn

        from moshpit.api import create_app

        app = create_app(args.db, lead_auto=True, meter_poll_s=_env_poll_s(), dispatch_auto=True)
        # The login URL goes to the terminal and nowhere else. No access log: the request line of the login holds the
        # one-time code, and a log file would keep it.
        print_login_url(app, f"http://{HOST}:{args.port}", _terminal())
        uvicorn.run(app, host=HOST, port=args.port, access_log=False)
        return 0
    if args.cmd == "login":
        return login(args.port, args.db)
    repo = args.repo.expanduser().resolve()
    path = args.db or db.default_db_path()
    try:
        # the same guard and the same denied set as a registration over the API (pathguard.denied_dirs)
        check_dir(str(repo), None, db_path=path)
    except FsError as e:
        print(f"error: {e.message} ({e.code})", file=sys.stderr)
        return 1
    try:
        if not (repo / ".moshpit").exists():
            write_template(repo, args.name or repo.name)
            print(f"wrote {repo / '.moshpit'}")
        db.init_db(path)
        conn = db.connect(path)
        pid = sync_project(conn, repo)
        print(f"project '{pid}' registered in {path}")
    except LoadError as e:
        print("invalid .moshpit files:", *e.problems, sep="\n  ", file=sys.stderr)
        return 2
    except (TemplateError, ProjectExists) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
