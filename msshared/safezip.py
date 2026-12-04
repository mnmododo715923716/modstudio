"""Bounded reading/extraction of untrusted ZIP/JAR archives."""
from __future__ import annotations

import os
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class ZipLimitError(ValueError):
    pass


@dataclass(frozen=True)
class ZipLimits:
    max_archive_bytes: int = 256 * 1024 * 1024
    max_entries: int = 20000
    max_total_uncompressed: int = 1024 * 1024 * 1024
    max_entry_uncompressed: int = 128 * 1024 * 1024
    max_ratio: int = 200  # per-entry compression ratio (zip bomb guard)


def safe_member_name(name: str) -> PurePosixPath:
    """Reject absolute paths, drive letters, backslashes and '..' components."""
    if not name or "\x00" in name or "\\" in name:
        raise ZipLimitError(f"unsafe entry name: {name!r}")
    p = PurePosixPath(name)
    if p.is_absolute() or (p.parts and ":" in p.parts[0]):
        raise ZipLimitError(f"absolute entry name: {name!r}")
    if any(part == ".." for part in p.parts):
        raise ZipLimitError(f"path traversal entry: {name!r}")
    return p


class SafeZip:
    """Opens an archive after checking size, entry count and declared sizes."""

    def __init__(self, path: str | os.PathLike, limits: ZipLimits | None = None):
        self.path = Path(path)
        self.limits = limits or ZipLimits()
        st = self.path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ZipLimitError("archive is not a regular file")
        if st.st_size > self.limits.max_archive_bytes:
            raise ZipLimitError(f"archive too large: {st.st_size} bytes")
        try:
            self.zf = zipfile.ZipFile(self.path)
        except zipfile.BadZipFile as exc:
            raise ZipLimitError(f"not a valid zip/jar: {exc}") from exc
        infos = self.zf.infolist()
        if len(infos) > self.limits.max_entries:
            raise ZipLimitError(f"too many entries: {len(infos)}")
        total = 0
        self.infos: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            safe_member_name(info.filename)
            if info.file_size > self.limits.max_entry_uncompressed:
                raise ZipLimitError(f"entry too large: {info.filename}")
            if info.compress_size and info.file_size / max(info.compress_size, 1) > self.limits.max_ratio and info.file_size > 1024 * 1024:
                raise ZipLimitError(f"suspicious compression ratio: {info.filename}")
            # symlink entries (unix mode in external_attr)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ZipLimitError(f"symlink entry not allowed: {info.filename}")
            total += info.file_size
            if total > self.limits.max_total_uncompressed:
                raise ZipLimitError("total uncompressed size over limit")
            self.infos[info.filename] = info

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self.zf.close()

    def names(self) -> list[str]:
        return list(self.infos)

    def has(self, name: str) -> bool:
        return name in self.infos

    def read(self, name: str, max_bytes: int | None = None) -> bytes:
        info = self.infos[name]
        limit = min(max_bytes or self.limits.max_entry_uncompressed, self.limits.max_entry_uncompressed)
        with self.zf.open(info) as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ZipLimitError(f"entry {name} exceeds read limit")
        return data

    def test(self) -> str | None:
        """CRC-check every entry; returns the first bad name or None."""
        return self.zf.testzip()

    def extract_all(self, dest: str | os.PathLike, strip_prefix: str = "") -> list[Path]:
        """Extract regular files/dirs under dest, refusing anything that escapes it."""
        root = Path(dest).resolve()
        root.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for name, info in self.infos.items():
            rel = name
            if strip_prefix:
                if not name.startswith(strip_prefix):
                    if name.rstrip("/") + "/" == strip_prefix:
                        continue
                    raise ZipLimitError(f"entry outside expected prefix: {name}")
                rel = name[len(strip_prefix):]
            if not rel:
                continue
            target = (root / safe_member_name(rel)).resolve()
            if target != root and root not in target.parents:
                raise ZipLimitError(f"entry escapes destination: {name}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with self.zf.open(info) as src, open(target, "wb") as out:
                remaining = info.file_size
                while True:
                    chunk = src.read(1 << 16)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ZipLimitError(f"entry larger than declared: {name}")
                    out.write(chunk)
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode & 0o111:
                target.chmod(0o755)
            written.append(target)
        return written
