"""Request body limits enforced before any route or multipart parser runs (security audit 2026-11-07, finding 3).

Starlette parses a multipart upload, spooling the file to /tmp (a 256 MiB tmpfs in the web container), before
the route can look at its size. So the limit lives here, in the ASGI layer:
- a declared Content-Length above the route's limit is answered 413 without reading the body;
- a body without Content-Length (chunked) is counted while it streams and cut off at the limit;
- concurrent uploads per worker are capped, so the temporary space all workers can take stays bounded
  (workers x MAX_CONCURRENT_UPLOADS x upload limit).
A reverse proxy in front of the web (README) should set a similar limit (e.g. nginx client_max_body_size).
"""
from __future__ import annotations

import json
import re

UPLOAD_PATH = re.compile(r"^/api/projects/[0-9a-f]{32}/uploads$")
MULTIPART_OVERHEAD = 64 * 1024        # boundaries and part headers around the file
API_LIMIT = 1024 * 1024               # JSON API bodies (longest: a 20 000-character requirement)
INTERNAL_LIMIT = 64 * 1024 * 1024     # supervisor event batches (token-protected)
MAX_CONCURRENT_UPLOADS = 4            # per worker process


class BodyTooLarge(Exception):
    pass


class BodyLimit:
    def __init__(self, app, upload_max_bytes: int):
        self.app = app
        self.upload_limit = upload_max_bytes + MULTIPART_OVERHEAD
        self.uploads_active = 0

    def limit_for(self, path: str) -> int:
        if UPLOAD_PATH.match(path):
            return self.upload_limit
        if path.startswith("/internal/"):
            return INTERNAL_LIMIT
        return API_LIMIT

    @staticmethod
    async def _reply(send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        limit = self.limit_for(path)
        declared = next((v for k, v in scope.get("headers", []) if k == b"content-length"), None)
        if declared is not None:
            if not declared.isdigit():
                return await self._reply(send, 400, "Content-Length 无效")
            if int(declared) > limit:
                return await self._reply(send, 413, f"请求体超过上限 {limit // 1024} KB")
        upload = bool(UPLOAD_PATH.match(path))
        if upload:
            if self.uploads_active >= MAX_CONCURRENT_UPLOADS:
                return await self._reply(send, 429, "同时进行的上传过多，请稍后再试")
            self.uploads_active += 1
        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not started:
                await self._reply(send, 413, f"请求体超过上限 {limit // 1024} KB")
        finally:
            if upload:
                self.uploads_active -= 1
