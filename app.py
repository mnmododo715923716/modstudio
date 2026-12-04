"""Mod Studio web entry point: `uvicorn app:app` (see docker/web.Dockerfile)."""
from __future__ import annotations

import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from msshared.profiles import load_profiles
from modstudio import admin, auth, billing, db, dbplace, drafts, files, internal, projects, tasks
from modstudio.config import load_settings, redact
from modstudio.bodylimit import BodyLimit
from modstudio.paths import Layout

STATIC = Path(__file__).parent / "static"
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def create_app(settings=None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.close_all()
        moved = dbplace.startup(settings)  # normally already done by `cli migrate` before uvicorn starts
        if moved:
            print(moved, flush=True)
        db.configure(settings.db_path)
        db.migrate()
        yield

    app = FastAPI(title="Mod Studio", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.layout = Layout(settings.data_dir)
    app.state.profiles = load_profiles(settings.profiles_dir)
    db.configure(settings.db_path)

    app.add_middleware(BodyLimit, upload_max_bytes=settings.upload_max_bytes)  # before multipart parsing

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        # Never leak secrets or stack traces to clients.
        return JSONResponse({"detail": redact(f"服务器内部错误：{type(exc).__name__}")}, status_code=500)

    for r in (auth.router, auth.admin_router, projects.router, tasks.router, files.router, admin.router, internal.router, billing.router, drafts.router):
        app.include_router(r)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # The page itself is never cached; its script/stylesheet URLs carry a content hash, so a browser that cached an
    # older app.js (StaticFiles sends no Cache-Control) still loads the new one right after an update.
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "style.css"):
        digest = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        page = page.replace(f"/static/{name}", f"/static/{name}?v={digest}")

    @app.get("/")
    def index():
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    return app


# Tests build their own app via create_app(settings) with MODSTUDIO_NO_AUTOAPP=1.
app = None if os.environ.get("MODSTUDIO_NO_AUTOAPP") else create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app or create_app(), host="0.0.0.0", port=8000)
