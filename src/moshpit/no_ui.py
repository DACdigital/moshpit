"""The page a browser gets while there are no web pages: how to build them. A build shows on the next reload."""

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

# no path in these texts: a phone that is not signed in reads the page
BUILD = ("In the moshpit folder run</p><pre>(cd ui &amp;&amp; npm install &amp;&amp; npm run build)</pre>"
         "<p>Then reload this page.")
OWN_FOLDER = ("MOSHPIT_UI_DIST names a folder with no built UI. Put a built UI there and reload this page, or unset "
              "it and start moshpit again.")
PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>moshpit: the UI is not built</title>
<style>
:root {{ color-scheme: light dark }}
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 34rem; margin: 0 auto; padding: 2rem 1rem }}
h1 {{ font-size: 1.4rem }}
pre {{ white-space: pre-wrap; border: 1px solid; border-radius: 6px; padding: .75rem }}
</style>
<h1>The UI is not built yet</h1>
<p>{how}</p>
</html>
"""


def install(app: FastAPI, dist: Path, files: type[StaticFiles], own_folder: bool) -> None:
    """Answer a page path with `PAGE` until `dist` has an index.html, then mount `files` there. Every other 404, the
    API's too, stays as it is."""
    page = PAGE.format(how=OWN_FOLDER if own_folder else BUILD)

    async def not_found(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)  # only a 404 comes here
        path = os.path.normpath(request.url.path.lstrip("/"))  # as StaticFiles reads it
        last = path.rsplit("/", 1)[-1]
        if request.method == "GET" and not path.startswith("v1") and ("." not in last or path == "."):
            if not (dist / "index.html").is_file():
                return HTMLResponse(page, status_code=404)
            app.mount("/", files(directory=dist, html=True), name="ui")  # built since the start
            return RedirectResponse(str(request.url))
        return await http_exception_handler(request, exc)

    app.add_exception_handler(404, not_found)
