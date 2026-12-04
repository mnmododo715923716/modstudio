"""Uploads (text logs), builds/downloads, MCP evidence, texture preview, source export.

Downloads map database IDs to files; no endpoint accepts a filesystem path from the
client except the asset preview, which is confined to the project's textures dir.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import secrets
import time
import unicodedata
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse

from msshared.pngmeta import read_png_info
from . import db
from .auth import User, current_user
from .paths import inside
from .projects import get_project

router = APIRouter(prefix="/api")

EXPORT_SKIP_DIRS = {".git", "build", ".gradle", "run", "runs", "logs", "out", ".modstudio", "bin", ".idea", "crash-reports", "node_modules"}
EXPORT_MAX_BYTES = 512 * 1024 * 1024
ASSET_PATH_RE = re.compile(r"^src/(main|client|generated)/resources/assets/[a-z0-9_.-]+/textures/[a-z0-9_./-]+\.png$")
SECURE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "private, no-store"}


def safe_display_name(name: str) -> str:
    name = unicodedata.normalize("NFC", name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    return (name.strip(" .") or "upload.log")[:120]


def decode_text(raw: bytes) -> tuple[str, str]:
    """Decode a log: UTF-8 (BOM ok), UTF-16 with BOM, GB18030. Rejects binary content."""
    if raw.startswith(b"\xef\xbb\xbf"):
        text, enc = raw[3:].decode("utf-8"), "utf-8-sig"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text, enc = raw.decode("utf-16"), "utf-16"
    else:
        try:
            text, enc = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            try:
                text, enc = raw.decode("gb18030"), "gb18030"
            except UnicodeDecodeError:
                raise ValueError("文件不是可识别编码的文本日志（支持 UTF-8/UTF-16/GBK）")
    if "\x00" in text:
        raise ValueError("文件包含二进制内容，只接受文本日志")
    ctrl = sum(1 for ch in text[:200000] if ord(ch) < 32 and ch not in "\r\n\t\x1b\x0c")
    if ctrl > max(10, len(text[:200000]) // 200):
        raise ValueError("文件包含过多控制字符，不像文本日志")
    return text, enc


def classify_log(text: str, name: str) -> str:
    head = text[:4000]
    if "---- Minecraft Crash Report ----" in head:
        return "crash_report"
    if "#  A fatal error has been detected by the Java Runtime Environment" in head:
        return "jvm_crash"
    if name.lower().startswith("debug") or "[DEBUG]" in head:
        return "debug_log"
    if re.search(r"\[\d\d:\d\d:\d\d\] \[[^\]]+/(INFO|WARN|ERROR)\]", head) or name.lower().startswith("latest"):
        return "latest_log"
    return "text_log"


@router.post("/projects/{pid}/uploads")
async def upload_log(pid: str, request: Request, file: UploadFile = File(...), user: User = Depends(current_user)):
    p = get_project(pid, user)
    if p["owner_id"] != user.id:
        raise HTTPException(403, "只能向自己的项目上传")
    st = request.app.state
    limit = st.settings.upload_max_bytes
    raw = await file.read(limit + 1)
    if len(raw) > limit:
        raise HTTPException(413, f"文件超过上限 {limit // 1024} KB")
    if len(raw) < st.settings.upload_min_bytes:
        raise HTTPException(400, "文件过小或为空")
    try:
        text, enc = decode_text(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    display = safe_display_name(file.filename or "")
    uid = secrets.token_hex(16)
    stored = f"{uid}.log"
    data = text.replace("\r\n", "\n").encode("utf-8")
    dest = st.layout.project_dir(pid, "uploads") / stored
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "xb") as f:
        f.write(data)
    kind = classify_log(text, display)
    with db.tx() as c:
        c.execute("INSERT INTO uploads(id, project_id, user_id, display_name, stored_name, size, sha256, encoding, kind, created_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)", (uid, pid, user.id, display, stored, len(data), hashlib.sha256(data).hexdigest(), enc, kind, time.time()))
    return {"id": uid, "display_name": display, "size": len(data), "encoding": enc, "kind": kind}


@router.get("/projects/{pid}/uploads")
def list_uploads(pid: str, user: User = Depends(current_user)):
    get_project(pid, user)
    rows = db.query("SELECT id, display_name, size, encoding, kind, created_at FROM uploads WHERE project_id=? ORDER BY created_at DESC", (pid,))
    return [dict(r) for r in rows]


@router.get("/uploads/{uid}/text")
def upload_text(uid: str, request: Request, user: User = Depends(current_user)):
    row = db.one("SELECT * FROM uploads WHERE id=?", (uid,))
    if not row:
        raise HTTPException(404, "不存在")
    get_project(row["project_id"], user)
    path = request.app.state.layout.project_dir(row["project_id"], "uploads") / row["stored_name"]
    return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace")[:2_000_000], headers=SECURE_HEADERS)


# ------------------------------------------------------------------ builds
def build_view(b: dict, profile: dict | None) -> dict:
    out = {k: b[k] for k in ("id", "task_id", "attempt", "build_no", "status", "test_status", "jar_name", "sha256", "size", "commit_sha",
                             "minecraft", "loader", "loader_version", "jdk", "mod_version", "created_at")}
    out["metadata"] = db.jloads(b["metadata"], {})
    insp = db.jloads(b["inspection"], {})
    out["checks"] = {"errors": insp.get("errors", []), "warnings": insp.get("warnings", []), "stats": insp.get("stats", {}),
                     "resources": {k: (insp.get("resources") or {}).get(k) for k in ("ok", "errors", "warnings", "stats")}}
    out["downloadable"] = b["status"] in ("candidate", "verified", "test_failed") and bool(b["stored_path"])
    out["install"] = {
        "notes": (profile or {}).get("game_runtime", {}).get("notes_zh", ""),
        "dependencies": [d for d in (profile or {}).get("dependencies", []) if d.get("kind") == "mod"],
        "game_java": (profile or {}).get("game_runtime", {}).get("java"),
    }
    return out


@router.get("/projects/{pid}/builds")
def list_builds(pid: str, request: Request, user: User = Depends(current_user)):
    p = get_project(pid, user)
    profile = request.app.state.profiles.get(p["profile_id"])
    rows = db.query("SELECT * FROM builds WHERE project_id=? ORDER BY build_no DESC", (pid,))
    return {"latest_build_id": p["latest_build_id"], "latest_verified_build_id": p["latest_verified_build_id"],
            "builds": [build_view(dict(r), profile) for r in rows]}


def _build_for(bid: int, user: User) -> dict:
    row = db.one("SELECT * FROM builds WHERE id=?", (bid,))
    if not row:
        raise HTTPException(404, "构建不存在")
    get_project(row["project_id"], user)
    return dict(row)


@router.get("/builds/{bid}/download")
def download_build(bid: int, request: Request, user: User = Depends(current_user)):
    b = _build_for(bid, user)
    if b["status"] not in ("candidate", "verified", "test_failed") or not b["stored_path"]:
        raise HTTPException(404, "该构建没有可下载的产物")
    path = Path(b["stored_path"])
    base = request.app.state.layout.artifacts(b["project_id"])
    if not inside(base, path) or not path.is_file():
        raise HTTPException(410, "产物文件缺失")
    return FileResponse(path, media_type="application/java-archive", filename=b["jar_name"],
                        headers={"X-Content-Type-Options": "nosniff", "X-Artifact-SHA256": b["sha256"]})


@router.get("/builds/{bid}/log")
def build_log(bid: int, request: Request, user: User = Depends(current_user)):
    b = _build_for(bid, user)
    path = Path(b["log_path"] or "")
    if not b["log_path"] or not inside(request.app.state.layout.artifacts(b["project_id"]), path):
        raise HTTPException(404, "没有构建日志")
    return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace")[-3_000_000:], headers=SECURE_HEADERS)


@router.get("/tests/{test_id}/files/{name}")
def test_file(test_id: int, name: str, request: Request, user: User = Depends(current_user)):
    t = db.one("SELECT tr.*, b.project_id, b.build_no FROM test_results tr JOIN builds b ON b.id=tr.build_id WHERE tr.id=?", (test_id,))
    if not t:
        raise HTTPException(404, "不存在")
    get_project(t["project_id"], user)
    if name not in db.jloads(t["evidence"], []):
        raise HTTPException(404, "文件不在测试证据列表中")
    base = request.app.state.layout.artifacts(t["project_id"]) / str(t["build_no"]) / "mcp"
    path = base / name
    if not inside(base, path):
        raise HTTPException(404, "不存在")
    media = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "json": "application/json"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
    return FileResponse(path, media_type=media, headers=SECURE_HEADERS)


# ------------------------------------------------------------------ assets preview
@router.get("/projects/{pid}/assets")
def list_assets(pid: str, request: Request, user: User = Depends(current_user)):
    p = get_project(pid, user)
    ws = request.app.state.layout.project_dir(pid, "workspace")
    out = []
    for root_rel in ("src/main/resources", "src/client/resources", "src/generated/resources"):
        tex_root = ws / root_rel / "assets" / p["mod_id"] / "textures"
        if not tex_root.is_dir() or not inside(ws, tex_root):
            continue
        for f in sorted(tex_root.rglob("*.png"))[:2000]:
            rel = f.relative_to(ws).as_posix()
            if f.is_symlink() or not ASSET_PATH_RE.match(rel):
                continue
            try:
                with open(f, "rb") as fh:
                    info = read_png_info(fh.read(4096))
            except (OSError, ValueError):
                continue
            mcmeta = f.with_name(f.name + ".mcmeta")
            out.append({"path": rel, "category": f.relative_to(tex_root).parts[0], "name": f.stem, "width": info.width,
                        "height": info.height, "alpha": info.has_alpha, "animated": mcmeta.is_file(), "mtime": f.stat().st_mtime})
    return out


@router.get("/projects/{pid}/assets/file")
def asset_file(pid: str, path: str, request: Request, user: User = Depends(current_user)):
    get_project(pid, user)
    if not ASSET_PATH_RE.match(path) or ".." in path.split("/"):
        raise HTTPException(400, "非法路径")
    ws = request.app.state.layout.project_dir(pid, "workspace")
    f = ws / path
    if not inside(ws, f) or not f.is_file() or f.stat().st_size > 4 * 1024 * 1024:
        raise HTTPException(404, "不存在")
    data = f.read_bytes()
    try:
        read_png_info(data)
    except ValueError:
        raise HTTPException(415, "不是 PNG")
    return Response(data, media_type="image/png", headers=SECURE_HEADERS)


# ------------------------------------------------------------------ export
@router.get("/projects/{pid}/export")
def export_source(pid: str, request: Request, history: bool = False, user: User = Depends(current_user)):
    p = get_project(pid, user)
    ws = request.app.state.layout.project_dir(pid, "workspace")
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(ws, followlinks=False):
            rel_dir = Path(dirpath).relative_to(ws)
            keep = []
            for d in dirnames:
                full = Path(dirpath) / d
                if full.is_symlink():
                    continue
                if rel_dir == Path(".") and d in EXPORT_SKIP_DIRS and not (history and d == ".git"):
                    continue
                if d in ("build", ".gradle") and rel_dir != Path("."):
                    continue
                keep.append(d)
            dirnames[:] = keep
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink() or not full.is_file() or name.endswith((".log", ".env")):
                    continue
                total += full.stat().st_size
                if total > EXPORT_MAX_BYTES:
                    raise HTTPException(413, "源码导出超过大小上限")
                zf.write(full, (Path(p["mod_id"]) / full.relative_to(ws)).as_posix())
    buf.seek(0)
    fname = f"{p['mod_id']}-source{'-with-git' if history else ''}.zip"
    return StreamingResponse(buf, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-Content-Type-Options": "nosniff"})
