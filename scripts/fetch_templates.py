#!/usr/bin/env python3
"""Download every profile's pinned template archive and verify its SHA-256.

Used by the dev image build (templates stage) and by admins/tests on the host.
Existing files with the right hash are kept; a wrong hash is always an error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import urllib.request
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, dest: Path, expected: str, retries: int = 3) -> None:
    if dest.exists() and sha256_file(dest) == expected:
        print(f"ok (cached) {dest.name}")
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "modstudio-template-fetch/1"})
            with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
            got = sha256_file(tmp)
            if got != expected:
                tmp.unlink(missing_ok=True)
                raise SystemExit(f"SHA-256 mismatch for {url}: expected {expected}, got {got}")
            tmp.replace(dest)
            print(f"ok {dest.name} {expected[:16]}")
            return
        except SystemExit:
            raise
        except Exception as exc:  # network errors: retry
            last = exc
            print(f"retry {attempt}/{retries} {url}: {exc}", file=sys.stderr)
    raise SystemExit(f"download failed: {url}: {last}")


def fetch_game_mod_jars(server: str, cfg: dict, dest: Path, root: Path, jdk: Path) -> int:
    """Pinned in-game mod jars of one MCP server, patched when the server declares game_mod_patch."""
    jars = cfg.get("game_mod_jars") or {}
    if not jars:
        return 0
    out = dest / server
    out.mkdir(parents=True, exist_ok=True)
    if not cfg.get("game_mod_patch"):
        for key, jar in jars.items():
            fetch(jar["upstream"]["url"], out / f"{key}.jar", jar["upstream"]["sha256"])
        return len(jars)
    import patch_mcp_bridge  # same directory; needs a JDK for javac
    upstream = out / "upstream"
    upstream.mkdir(exist_ok=True)
    for key, jar in jars.items():
        fetch(jar["upstream"]["url"], upstream / f"{key}.jar", jar["upstream"]["sha256"])
    try:
        patch_mcp_bridge.build_all(cfg, upstream, out, jdk, root=root)
    except patch_mcp_bridge.PatchError as e:
        raise SystemExit(f"{server}: {e}")
    shutil.rmtree(upstream)
    return len(jars)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", default=str(Path(__file__).resolve().parent.parent / "profiles"))
    ap.add_argument("--dest", required=True)
    ap.add_argument("--mcp-config", help="also fetch pinned in-game mod jars declared by MCP servers (game_mod_jars)")
    ap.add_argument("--mcp-dest", help="destination for MCP game mod jars: <dest>/<server>/<mc>-<loader>.jar")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="repo root (for vendor/ patches)")
    ap.add_argument("--jdk", default="/opt/jdk/21", help="JDK that compiles patched game mod classes")
    args = ap.parse_args()
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    for pf in sorted(Path(args.profiles).glob("*.json")):
        data = json.loads(pf.read_text(encoding="utf-8"))
        tpl = data.get("template")
        if not tpl:
            continue
        fetch(tpl["url"], dest / tpl["file"], tpl["sha256"])
        count += 1
    print(f"{count} templates verified in {dest}")
    if args.mcp_config:
        mcp = json.loads(Path(args.mcp_config).read_text(encoding="utf-8"))
        n = sum(fetch_game_mod_jars(server, cfg, Path(args.mcp_dest), Path(args.root), Path(args.jdk))
                for server, cfg in mcp.get("servers", {}).items())
        print(f"{n} MCP game mod jars verified in {args.mcp_dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
