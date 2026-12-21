import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Scope

from wbforms.api import gnd_import, wd_migrate
from wbforms.api.auth import login_user
from wbforms.api.frontend import router as frontend_router
from wbforms.api.oauth import router as oauth_router
from wbforms.codegen import get_routers
from wbforms.http import aclose_http_client
from wbforms.localdata import sync_local_data
from wbforms.settings import log_effective_settings


def _setup_logging() -> None:
    level = logging.getLevelName(os.getenv("LOG_LEVEL", "DEBUG").upper())
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-8s %(name)s - %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(handler)
    # Suppress noisy third-party loggers
    for noisy in ("httpx", "httpcore", "hpack", "wikibaseintegrator"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.basicConfig(level=level)


_setup_logging()
log_effective_settings()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Startup-Abgleich der lokalen Daten (YAML <-> SQLite): neuer/changed
    # Quellen ingestieren bzw. re-ingestieren (QID-Links bleiben über den
    # row_key erhalten), entfernte Quellen deaktivieren. Läuft im Threadpool,
    # damit der Event-Loop nicht blockiert; ein Fehler darf den Start nicht
    # verhindern — die Suche läuft dann auf dem letzten DB-Stand.
    try:
        summary = await run_in_threadpool(sync_local_data)
        if any(summary[k] for k in ("ingested", "reingested", "reactivated", "deactivated")):
            logger.info("Local data sync: %s", summary)
    except Exception:
        logger.exception("Local data sync failed; local data search uses the last DB state")
    yield
    # Close the shared outbound HTTP client (Gegenstellen proxies) on shutdown
    await aclose_http_client()


app = FastAPI(lifespan=_lifespan)

_STATIC_DIR = Path(__file__).parent / "static"


class _RevalidatingStaticFiles(StaticFiles):
    """StaticFiles that send `Cache-Control: no-cache` on every response.

    Without an explicit Cache-Control header browsers fall back to heuristic
    caching and can keep serving stale JavaScript for days after a deploy.
    With `no-cache` the browser revalidates via ETag on every load and gets
    the current file immediately (304 when unchanged), so frontend changes
    propagate on the next page load without bumping any URL prefix.
    """

    def file_response(
        self,
        full_path: os.PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", _RevalidatingStaticFiles(directory=str(_STATIC_DIR)), name="static")
# Dated prefix from the DNS cut-over on 2026-09-07: back then it forced browsers
# to fetch fresh JavaScript from the new server instead of reusing the old
# server's cached files. With _RevalidatingStaticFiles above it is no longer
# load-bearing and does not need bumping on deploys; it is kept so existing
# URLs keep working. The HTML shell (served no-store) loads all executable
# assets from this namespace; /static remains for image URLs and API clients.
app.mount(
    "/static-sxrm-20261220",
    _RevalidatingStaticFiles(directory=str(_STATIC_DIR)),
    name="static-sxrm-20261220",
)

for router in get_routers():
    app.include_router(router)

app.include_router(wd_migrate.router)
app.include_router(gnd_import.router)
app.include_router(oauth_router)

# Frontend router last so it doesn't shadow API routes
app.include_router(frontend_router)


@app.post("/token")
async def login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]):
    return await login_user(form_data.username, form_data.password)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
