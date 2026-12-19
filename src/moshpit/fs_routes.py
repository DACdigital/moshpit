"""POST /v1/fs/choose-folder: the folder dialog on the moshpit computer, and the FsError handler."""

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from moshpit import folder_dialog, pathguard

router = APIRouter(prefix="/v1/fs")


@router.post("/choose-folder")
def choose_folder(request: Request):
    """Open the OS folder dialog on the server's desktop. The chosen path gets the same check as a typed one.

    Returns `{cancelled, path}`. Errors: NO_DESKTOP, FOLDER_DIALOG_BUSY, FOLDER_DIALOG_TIMEOUT, PATH_*.
    """
    try:
        path = folder_dialog.choose_folder()
        if path is None:
            return {"cancelled": True, "path": None}
        real = pathguard.check_dir(path, request.app.state.runs.data_dir)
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
