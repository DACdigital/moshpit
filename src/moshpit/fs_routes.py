"""POST /v1/fs/choose-folder: the folder dialog on the moshpit computer, and the FsError handler."""

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from moshpit import folder_dialog, pathguard
from moshpit.workers.claude import sandbox_enabled

router = APIRouter(prefix="/v1/fs")


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")  # the same set as the session gate; any port


def _host_name(host: str) -> str:
    return host if host.endswith("]") else host.rsplit(":", 1)[0]


def _foreign_host(request: Request) -> bool:
    """True when the Host header is not a loopback name. A page on evil.example rebound to 127.0.0.1 sends a Host and
    an Origin that agree, so the Origin check alone would pass it."""
    return _host_name(request.headers.get("host", "")) not in LOOPBACK_HOSTS


def _from_own_ui(request: Request) -> bool:
    """True only for a request from moshpit's own UI. The routes behind it open a window on the desktop or store a
    command, so a request from any other web page must not reach them.

    Allowed: an Origin equal to the origin this server was reached on (scheme://host:port), or no Origin and
    `Sec-Fetch-Site` same-origin/none (a browser always sends one or the other). A `Sec-Fetch-Site` of cross-site or
    same-site is refused whatever the Origin. Same rule and code (FOREIGN_ORIGIN) as the session gate; when that
    gate lands it covers this route and this check can go. The Vite dev server rewrites its own Origin to the API's
    (ui/vite.config.ts), so it passes too. The Host must be loopback (see `_foreign_host`).
    """
    h = request.headers
    site = h.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = h.get("origin")
    if origin is None:
        return site is not None
    host = h.get("host")
    return bool(host) and origin == f"{request.url.scheme}://{host}"


SANDBOX_OFF_MESSAGE = ("Agents run without the sandbox, so commands cannot be accepted. "
                       "Start moshpit with the sandbox on.")


def sandbox_off_message() -> str | None:
    """Why no command can be adopted or set now, or None. Without the sandbox an agent's Bash is another program of
    this user on this machine, so it could send the headers the UI sends."""
    return None if sandbox_enabled() else SANDBOX_OFF_MESSAGE


def _forbidden(code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": []}}, status_code=403)


def refuse_unless_operator_ui(request: Request, *, writes_commands: bool) -> JSONResponse | None:
    """The one guard of routes meant for the operator: the 403 to answer with, or None to go on. A route that adopts
    or sets a command passes `writes_commands`."""
    if _foreign_host(request):
        return _forbidden("FOREIGN_HOST", "moshpit answers on its loopback address only")
    if not _from_own_ui(request):
        return _forbidden("FOREIGN_ORIGIN", "this request must come from the moshpit UI")
    off = sandbox_off_message() if writes_commands else None
    return _forbidden("SANDBOX_OFF", off) if off else None


@router.post("/choose-folder")
def choose_folder(request: Request):
    """Open the OS folder dialog on the server's desktop. The chosen path gets the same check as a typed one.

    Returns `{cancelled, path}`. Errors: FOREIGN_HOST, FOREIGN_ORIGIN, FS_ROOTS_INVALID, NO_DESKTOP, FOLDER_DIALOG_BUSY (409),
    FOLDER_DIALOG_TIMEOUT (504), FOLDER_DIALOG_BAD_OUTPUT (502), PATH_*.
    """
    refused = refuse_unless_operator_ui(request, writes_commands=False)
    if refused:
        return refused
    try:
        pathguard.allowed_roots()  # a bad fs.roots refuses before any dialog opens
        path = folder_dialog.choose_folder()
        if path is None:
            return {"cancelled": True, "path": None}
        real = pathguard.check_dir(path, request.app.state.runs.data_dir, db_path=request.app.state.db_path)
    except (folder_dialog.DialogError, pathguard.FsError) as e:
        return _error(e)
    return {"cancelled": False, "path": str(real)}


def _error(e: folder_dialog.DialogError | pathguard.FsError) -> JSONResponse:
    return JSONResponse({"error": {"code": e.code, "message": e.message, "details": []}}, status_code=e.status)


def install(app: FastAPI) -> None:
    @app.exception_handler(pathguard.FsError)
    async def _fs_error(_: Request, e: pathguard.FsError):
        return _error(e)

    app.include_router(router)
