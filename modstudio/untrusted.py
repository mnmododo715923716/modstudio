"""Reading files that a task container can write (its /task/out, i.e. <data>/tasks/<id>/out on the host).

The container can replace any file or directory there at any moment, including with a symlink that points
at something only the web can read (another project's files, the database). Checking a path and opening it
again later is therefore a race (security audit 2026-11-07, findings 4 and 5). Here every path component
below the trusted base is opened relative to its parent's descriptor with O_NOFOLLOW, the final file is
checked with fstat on the descriptor that is then read, and its content is copied into a file only the
control program can write. Callers validate and publish that private copy, never the original path.

On platforms without O_NOFOLLOW/dir_fd (Windows development and tests) the lstat-based fallback below is
used; the production web container is Linux.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

SAFE_OPEN = hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd


class UntrustedFileError(ValueError):
    """The file is missing, not a regular file, reached through a symlink, or too large."""


def _open_fd(base: Path, parts: list[str]) -> int:
    if not parts or any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts):
        raise UntrustedFileError("非法路径")
    if SAFE_OPEN:
        dfd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                try:
                    nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
                except OSError as exc:
                    raise UntrustedFileError(f"目录 {part} 不可用或是符号链接（{exc.strerror}）") from exc
                os.close(dfd)
                dfd = nfd
            try:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError as exc:
                raise UntrustedFileError(f"{parts[-1]} 不可用或是符号链接（{exc.strerror}）") from exc
        finally:
            os.close(dfd)
    else:
        p = base
        for part in parts:
            p = p / part
            if p.is_symlink():
                raise UntrustedFileError(f"{part} 是符号链接")
        try:
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            raise UntrustedFileError(f"{parts[-1]} 不可用（{exc.strerror}）") from exc
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise UntrustedFileError(f"{parts[-1]} 不是普通文件")
    return fd


def copy_out(base: Path, parts: list[str], dest: Path, max_bytes: int) -> tuple[int, str]:
    """Copy base/parts... into dest (created exclusively; the caller owns its directory). Returns
    (size, sha256) of what was copied. Raises UntrustedFileError; never leaves a partial dest behind."""
    fd = _open_fd(base, parts)
    h, size = hashlib.sha256(), 0
    src = os.fdopen(fd, "rb", closefd=True)
    try:
        out = open(dest, "xb")
    except BaseException:
        src.close()
        raise
    try:
        with src, out:
            while True:
                block = src.read(1 << 20)
                if not block:
                    break
                size += len(block)
                if size > max_bytes:
                    raise UntrustedFileError(f"{parts[-1]} 超过 {max_bytes // (1024 * 1024)} MB 上限")
                h.update(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        try:
            dest.unlink()
        except OSError:
            pass
        raise
    return size, h.hexdigest()


def read_text(base: Path, parts: list[str], max_bytes: int) -> str:
    """Whole small text file (result.json) through the same descriptor checks."""
    fd = _open_fd(base, parts)
    with os.fdopen(fd, "rb", closefd=True) as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UntrustedFileError(f"{parts[-1]} 过大")
    return data.decode("utf-8", errors="replace")
