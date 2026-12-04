#!/usr/bin/env python3
"""Build the patched in-game bridge mod jars of the game-test MCP from pinned inputs.

The bridge mod's shared classes (packages/common) only use the JDK and reflection, so a fix there
does not need the per-loader Gradle builds: the patched sources are compiled against the pinned
upstream release jar itself and only those classes are replaced in it. Every other entry of the
jar stays as released. Inputs are verified by SHA-256: the upstream jar (game_mod_jars[*].upstream),
the upstream source files at a fixed commit (game_mod_patch.sources), and the patch in vendor/.

Used by fetch_templates.py during the dev image build; operators can run it directly:
  python scripts/patch_mcp_bridge.py --upstream-dir <dir with <mc>-<loader>.jar> --out-dir out/
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMON_PKG = "xyz/langyo/minecraft/mcp/common/"
# Fixed timestamp for the entries this script adds, so the output only depends on the inputs.
ZIP_EPOCH = (2026, 10, 30, 0, 0, 0)


class PatchError(Exception):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_unified_diff(files: dict[str, str], patch: str, strip: int = 1) -> dict[str, str]:
    """Apply a unified diff to {path: text}. Strict: every hunk must match exactly where it says."""
    out = dict(files)
    lines = patch.splitlines()
    i = 0
    while i < len(lines):
        if not lines[i].startswith("--- ") or i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            i += 1
            continue
        path = "/".join(lines[i + 1][4:].split("\t")[0].strip().split("/")[strip:])
        if path not in out:
            raise PatchError(f"patch touches {path}, which is not among the pinned sources")
        src = out[path].split("\n")
        result, pos = [], 0
        i += 2
        while i < len(lines) and lines[i].startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[i])
            if not m:
                raise PatchError(f"bad hunk header in {path}: {lines[i]}")
            start = int(m.group(1)) - (0 if m.group(2) == "0" else 1)
            old_left = int(m.group(2) if m.group(2) is not None else 1)
            new_left = int(m.group(4) if m.group(4) is not None else 1)
            if start < pos:
                raise PatchError(f"overlapping hunks in {path}")
            result.extend(src[pos:start])
            pos = start
            i += 1
            # Consume exactly the lines the header announces (a following "--- a/..." is the next file).
            while i < len(lines) and (old_left > 0 or new_left > 0 or lines[i].startswith("\\")):
                tag, text = lines[i][:1], lines[i][1:]
                if tag not in (" ", "-", "+", "\\"):
                    raise PatchError(f"bad hunk line in {path}: {lines[i]!r}")
                old_left -= tag in (" ", "-")
                new_left -= tag in (" ", "+")
                if tag in (" ", "-"):
                    if pos >= len(src) or src[pos] != text:
                        raise PatchError(f"hunk does not match {path} at line {pos + 1}")
                    if tag == " ":
                        result.append(text)
                    pos += 1
                elif tag == "+":
                    result.append(text)
                i += 1
        result.extend(src[pos:])
        out[path] = "\n".join(result)
    return out


def class_release(jar: zipfile.ZipFile, probe: str) -> int:
    """Java release of the jar's own classes (class file major version - 44)."""
    data = jar.read(COMMON_PKG + probe + ".class")
    return int.from_bytes(data[6:8], "big") - 44


def rewrite_jar(upstream: Path, out: Path, classes: dict[str, bytes], replaced: list[str], note: str) -> None:
    """Copy the upstream jar, replacing every class of the `replaced` top-level names (and their inner
    classes) with `classes`, in the original entry order; adds META-INF/modstudio-patch.txt."""
    names = re.compile("^" + re.escape(COMMON_PKG) + "(" + "|".join(map(re.escape, replaced)) + r")(\$[^/]*)?\.class$")
    tmp = out.with_suffix(".part")
    with zipfile.ZipFile(upstream) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        inserted = False
        for info in src.infolist():
            if names.match(info.filename):
                if not inserted:
                    for name in sorted(classes):
                        zi = zipfile.ZipInfo(name, date_time=info.date_time)
                        zi.compress_type, zi.external_attr = zipfile.ZIP_DEFLATED, info.external_attr
                        zi.create_system = info.create_system
                        dst.writestr(zi, classes[name])
                    inserted = True
                continue
            dst.writestr(info, src.read(info.filename))
        if not inserted:
            raise PatchError(f"{upstream.name} has none of the classes {replaced}")
        zi = zipfile.ZipInfo("META-INF/modstudio-patch.txt", date_time=ZIP_EPOCH)
        zi.compress_type, zi.create_system = zipfile.ZIP_DEFLATED, 0
        dst.writestr(zi, note)
    tmp.replace(out)


def compile_sources(sources: dict[str, str], classpath: Path, release: int, jdk: Path) -> dict[str, bytes]:
    """javac the given sources against the upstream jar; returns {jar entry name: class bytes}."""
    with tempfile.TemporaryDirectory() as tmp:
        src_dir, out_dir = Path(tmp, "src"), Path(tmp, "out")
        files = []
        for rel, text in sources.items():
            p = src_dir / Path(rel).name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
            files.append(str(p))
        cmd = [str(jdk / "bin" / "javac"), "-nowarn", "-proc:none", "-encoding", "UTF-8", "--release", str(release),
               "-cp", str(classpath), "-d", str(out_dir), *files]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise PatchError(f"javac failed:\n{r.stdout}{r.stderr}")
        return {p.relative_to(out_dir).as_posix(): p.read_bytes() for p in sorted(out_dir.rglob("*.class"))}


def load_sources(patch_cfg: dict, source_dir: Path | None) -> dict[str, str]:
    """The pinned upstream source files, from a local checkout or from GitHub at the pinned commit."""
    out = {}
    for rel, expected in patch_cfg["sources"].items():
        if source_dir is not None:
            data = (source_dir / rel).read_bytes()
        else:
            url = f"https://raw.githubusercontent.com/{patch_cfg['repo']}/{patch_cfg['commit']}/{rel}"
            req = urllib.request.Request(url, headers={"User-Agent": "modstudio-bridge-patch/1"})
            for attempt in range(1, 4):
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        data = resp.read()
                    break
                except OSError as e:  # network errors: retry; a wrong hash below is never retried
                    if attempt == 3:
                        raise PatchError(f"download failed: {url}: {e}")
                    print(f"retry {attempt}/3 {url}: {e}", file=sys.stderr)
        if sha256_bytes(data) != expected:
            raise PatchError(f"SHA-256 mismatch for upstream source {rel}: expected {expected}, got {sha256_bytes(data)}")
        out[rel] = data.decode("utf-8")
    return out


def build_all(server_cfg: dict, upstream_dir: Path, out_dir: Path, jdk: Path, root: Path = ROOT,
              source_dir: Path | None = None) -> dict[str, str]:
    """Build every game_mod_jars entry; returns {key: sha256 of the patched jar}. The upstream jars
    must already be in upstream_dir as <key>.jar with the pinned upstream SHA-256."""
    patch_cfg = server_cfg["game_mod_patch"]
    patch_file = root / patch_cfg["patch"]
    patch_text = patch_file.read_text(encoding="utf-8")
    if sha256_bytes(patch_text.encode("utf-8")) != patch_cfg["patch_sha256"]:
        raise PatchError(f"{patch_cfg['patch']} does not match game_mod_patch.patch_sha256")
    patched = apply_unified_diff(load_sources(patch_cfg, source_dir), patch_text)
    replaced = [Path(rel).stem for rel in patched]
    out_dir.mkdir(parents=True, exist_ok=True)
    results = {}
    for key, jar_cfg in server_cfg["game_mod_jars"].items():
        upstream = upstream_dir / f"{key}.jar"
        got = sha256_bytes(upstream.read_bytes())
        if got != jar_cfg["upstream"]["sha256"]:
            raise PatchError(f"{upstream} is not the pinned upstream jar ({got})")
        with zipfile.ZipFile(upstream) as z:
            release = class_release(z, replaced[0])
        classes = compile_sources(patched, upstream, release, jdk)
        note = (f"Mod Studio patch {patch_cfg['id']} of {jar_cfg['upstream']['url']}\n"
                f"upstream sha256: {jar_cfg['upstream']['sha256']}\n"
                f"upstream source: github.com/{patch_cfg['repo']} @ {patch_cfg['commit']}\n"
                f"patch: {patch_cfg['patch']} (sha256 {patch_cfg['patch_sha256']})\n"
                f"replaced classes: {', '.join(sorted(classes))}\n")
        out = out_dir / f"{key}.jar"
        rewrite_jar(upstream, out, classes, replaced, note)
        results[key] = sha256_bytes(out.read_bytes())
        expected = jar_cfg.get("sha256")
        if expected and results[key] != expected:
            raise PatchError(f"patched {key}.jar has SHA-256 {results[key]}, config pins {expected}")
        print(f"ok patched {key}.jar (--release {release}) {results[key][:16]}")
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mcp-config", default=str(ROOT / "config" / "mcp.json"))
    ap.add_argument("--server", default="minecraft-mod")
    ap.add_argument("--upstream-dir", required=True, help="directory with the pinned upstream jars as <mc>-<loader>.jar")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--source-dir", help="local checkout of the upstream repo (default: download at the pinned commit)")
    ap.add_argument("--jdk", default="/opt/jdk/21", help="JDK used to compile (javac --release follows each jar)")
    ap.add_argument("--print-sha256", action="store_true", help="ignore pinned output hashes and print the new ones")
    args = ap.parse_args()
    cfg = json.loads(Path(args.mcp_config).read_text(encoding="utf-8"))["servers"][args.server]
    if args.print_sha256:
        cfg = {**cfg, "game_mod_jars": {k: {**v, "sha256": None} for k, v in cfg["game_mod_jars"].items()}}
    try:
        results = build_all(cfg, Path(args.upstream_dir), Path(args.out_dir), Path(args.jdk),
                            source_dir=Path(args.source_dir) if args.source_dir else None)
    except PatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
