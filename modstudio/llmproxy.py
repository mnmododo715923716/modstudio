"""Model credential proxy for task containers (security audit 2026-11-07, finding 6).

Task containers run Claude with full shell access, so anything in their environment can be read and sent
anywhere. They therefore get no provider key: their ANTHROPIC_BASE_URL points here and their token is a
per-task token (msshared.proxytoken). This service holds the real key, checks the token, and forwards only
model API paths to the configured provider, streaming the response back unchanged (SSE included).

Routes (task network only; the port is never published):
  /anthropic/v1/...         -> ANTHROPIC_BASE_URL/v1/...     with the configured Authorization / x-api-key
  /image/v1/images/...      -> IMAGE_API_BASE_URL/v1/images/... with Authorization: Bearer IMAGE_API_KEY
  /healthz                  -> 200 when configured
Environment (only these; the service does not get the rest of .env): ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN,
ANTHROPIC_API_KEY, MODSTUDIO_PROVIDER_AUTH, IMAGE_API_ENABLED, IMAGE_API_BASE_URL, IMAGE_API_KEY, MODSTUDIO_PROXY_KEY.
"""
from __future__ import annotations

import contextlib
import logging
import os

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from msshared import proxytoken
from .config import provider_from_env

MAX_BODY = 32 * 1024 * 1024
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
       "host", "content-length", "authorization", "x-api-key"}
log = logging.getLogger("modstudio.llmproxy")


def upstreams(env: dict) -> dict:
    """name -> (base_url, allowed path prefix, auth headers). Built once from the environment."""
    out = {}
    pc = provider_from_env(env)
    if pc.base_url and pc.credential and not pc.errors:
        auth = {"authorization": f"Bearer {pc.credential}"} if pc.auth_mode == "auth_token" else {"x-api-key": pc.credential}
        out["anthropic"] = (pc.base_url.rstrip("/"), "/v1/", auth)
    if env.get("IMAGE_API_ENABLED", "").strip().lower() in ("1", "true", "yes", "on") and env.get("IMAGE_API_BASE_URL"):
        key = env.get("IMAGE_API_KEY", "")
        out["image"] = (env["IMAGE_API_BASE_URL"].rstrip("/"), "/v1/images/", {"authorization": f"Bearer {key}"} if key else {})
    return out


def create_app(env: dict | None = None) -> Starlette:
    env = dict(env if env is not None else os.environ)
    key = env.get("MODSTUDIO_PROXY_KEY", "")
    routes_up = upstreams(env)
    client = httpx.AsyncClient(timeout=httpx.Timeout(connect=30, read=900, write=120, pool=30), follow_redirects=False)

    def error(status: int, message: str) -> JSONResponse:  # Anthropic-style error body, readable by Claude Code
        return JSONResponse({"type": "error", "error": {"type": "proxy_error", "message": message}}, status_code=status)

    async def health(request: Request):
        ok = len(key) >= proxytoken.MIN_KEY_LEN and "anthropic" in routes_up
        return JSONResponse({"ok": ok, "upstreams": sorted(routes_up)}, status_code=200 if ok else 503)

    async def forward(request: Request):
        name, path = request.path_params["upstream"], "/" + request.path_params["path"]
        target = routes_up.get(name)
        if target is None or not path.startswith(target[1]) or ".." in path:
            return error(404, "not a model API path")
        token = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        task_id = proxytoken.verify(key, token)
        if task_id is None:
            return error(401, "invalid or expired task token")
        declared = request.headers.get("content-length")
        if declared and (not declared.isdigit() or int(declared) > MAX_BODY):
            return error(413, "request too large")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return error(413, "request too large")
        base, _, auth = target
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        headers.update(auth)
        upstream = client.build_request(request.method, base + path, params=request.query_params, headers=headers, content=bytes(body))
        try:
            resp = await client.send(upstream, stream=True)
        except httpx.HTTPError as exc:
            log.warning("task %s: upstream %s unreachable: %s", task_id[:8], name, type(exc).__name__)
            return error(502, f"upstream unreachable: {type(exc).__name__}")
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in HOP}
        return StreamingResponse(resp.aiter_raw(), status_code=resp.status_code, headers=out_headers, background=BackgroundTask(resp.aclose))

    @contextlib.asynccontextmanager
    async def lifespan(app):
        yield
        await client.aclose()

    return Starlette(routes=[Route("/healthz", health), Route("/{upstream}/{path:path}", forward, methods=["GET", "POST"])],
                     lifespan=lifespan)


app = create_app() if os.environ.get("MODSTUDIO_NO_AUTOAPP") != "1" else None
