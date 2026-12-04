"""Optional external image model provider (platform variables IMAGE_API_*).

Implemented protocol: OpenAI-compatible `POST {IMAGE_API_BASE_URL}/v1/images/generations`
  request  {"model", "prompt", "n": 1, "size", "response_format": "b64_json"}
  response {"data": [{"b64_json": "..."} | {"url": "https://..."}]}
with timeouts, bounded retries (429/5xx/network), download/format validation and pixel-art
post-processing (background removal, crop, square pad, downscale, palette quantize, binary
alpha). ComfyUI and other protocols are NOT implemented. Procedural art (mcart) never
depends on this module.
"""
from __future__ import annotations

import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from PIL import Image

MAX_DOWNLOAD = 16 * 1024 * 1024
MAX_EDGE = 4096
SUPPORTED = ("openai_images",)


class ImageProviderError(RuntimeError):
    pass


@dataclass
class ImageProviderConfig:
    enabled: bool
    protocol: str
    base_url: str
    api_key: str
    model: str

    @classmethod
    def from_env(cls, env: dict | None = None) -> "ImageProviderConfig":
        e = env if env is not None else os.environ
        return cls(e.get("IMAGE_API_ENABLED", "").lower() in ("1", "true", "yes", "on"), e.get("IMAGE_API_PROTOCOL", "openai_images"),
                   e.get("IMAGE_API_BASE_URL", "").rstrip("/"), e.get("IMAGE_API_KEY", ""), e.get("IMAGE_MODEL_ID", ""))

    def problems(self) -> list[str]:
        if not self.enabled:
            return ["外部图像接口未启用（IMAGE_API_ENABLED=0）；请使用 mcart 程序化生成"]
        out = []
        if self.protocol not in SUPPORTED:
            out.append(f"IMAGE_API_PROTOCOL={self.protocol} 未实现（仅支持 {SUPPORTED}）")
        if not self.base_url.startswith(("https://", "http://")):
            out.append("IMAGE_API_BASE_URL 必须是 http(s) URL")
        if not self.model:
            out.append("IMAGE_MODEL_ID 为空")
        return out


def _request(cfg: ImageProviderConfig, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(f"{cfg.base_url}/v1/images/generations", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(MAX_DOWNLOAD * 2)
    return json.loads(raw)


def _download(url: str, timeout: float) -> bytes:
    if not url.startswith("https://") and not url.startswith("http://127.0.0.1") and not url.startswith("http://localhost"):
        raise ImageProviderError("图像 URL 必须是 https")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "modstudio-imagegen/1"}), timeout=timeout) as r:
        data = r.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ImageProviderError("下载的图像过大")
    return data


def generate(cfg: ImageProviderConfig, prompt: str, size: str = "1024x1024", retries: int = 3, timeout: float = 120.0) -> bytes:
    probs = cfg.problems()
    if probs:
        raise ImageProviderError("; ".join(probs))
    body = {"model": cfg.model, "prompt": prompt[:4000], "n": 1, "size": size, "response_format": "b64_json"}
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            data = _request(cfg, body, timeout)
            item = (data.get("data") or [{}])[0]
            if item.get("b64_json"):
                raw = base64.b64decode(item["b64_json"], validate=True)
                if len(raw) > MAX_DOWNLOAD:
                    raise ImageProviderError("返回的图像过大")
                return raw
            if item.get("url"):
                return _download(item["url"], timeout)
            raise ImageProviderError(f"响应中没有图像数据: {str(data)[:200]}")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (408, 409, 429, 500, 502, 503, 504):
                raise ImageProviderError(f"图像接口返回 HTTP {exc.code}: {exc.read(300).decode('utf-8', 'replace')}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
        time.sleep(min(30, 2 ** attempt))
    raise ImageProviderError(f"图像接口重试 {retries} 次后仍失败: {last}")


def decode_validated(raw: bytes) -> Image.Image:
    Image.MAX_IMAGE_PIXELS = MAX_EDGE * MAX_EDGE
    try:
        im = Image.open(io.BytesIO(raw))
        if im.format not in ("PNG", "JPEG", "WEBP"):
            raise ImageProviderError(f"不支持的图像格式 {im.format}")
        if max(im.size) > MAX_EDGE:
            raise ImageProviderError(f"图像尺寸过大 {im.size}")
        im.load()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ImageProviderError(f"图像无效: {exc}") from exc
    return im.convert("RGBA")


def remove_background(im: Image.Image, tolerance: int = 40) -> Image.Image:
    """If the image is opaque, flood-fill from the corners with the corner colour → transparent."""
    if im.getextrema()[3][0] < 250:
        return im
    px = im.load()
    w, h = im.size
    seen = bytearray(w * h)
    stack = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    ref = px[0, 0]
    while stack:
        x, y = stack.pop()
        if not (0 <= x < w and 0 <= y < h) or seen[y * w + x]:
            continue
        seen[y * w + x] = 1
        c = px[x, y]
        if sum(abs(c[i] - ref[i]) for i in range(3)) > tolerance:
            continue
        px[x, y] = (c[0], c[1], c[2], 0)
        stack.extend(((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)))
    return im


def to_pixel_art(im: Image.Image, size: int, colors: int = 16, keep_background: bool = False) -> Image.Image:
    if not keep_background:
        im = remove_background(im)
    bbox = im.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if bbox and not keep_background:
        im = im.crop(bbox)
    side = max(im.size)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
    small = square.resize((size, size), Image.BOX)
    alpha = small.getchannel("A").point(lambda a: 255 if a >= 128 else 0)
    rgb = small.convert("RGB").quantize(colors=colors, method=Image.Quantize.MEDIANCUT).convert("RGB")
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out
