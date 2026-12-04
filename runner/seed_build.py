"""Image build step (runs as the 'agent' user): create the key-less config seed.

1. Register every system MCP server at user scope with `claude mcp add`.
2. Verify with `claude mcp get/list` and a real initialize + tools/list handshake.
3. Install pinned global skills (copy mode) into the seed config dir.
4. Write the seed manifest (versions, tool list, hashes) used at run time.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import mcp_probe
from .seed_sync import platform_settings

SEED = Path(os.environ.get("MODSTUDIO_SEED", "/opt/modstudio/seed"))
CONFIG = Path("/opt/modstudio/config")
REAL_CLAUDE = "/opt/modstudio/npm/bin/claude"


def run(argv: list[str], env: dict, check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess:
    print("+", " ".join(argv), flush=True)
    cp = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
    print(cp.stdout[-4000:], cp.stderr[-4000:], sep="\n", flush=True)
    if check and cp.returncode != 0:
        raise SystemExit(f"command failed ({cp.returncode}): {argv}")
    return cp


def skill_source(sk: dict) -> str:
    """Pinned source string for the skills CLI (GitHub tree URL at a commit, or vendored dir)."""
    if sk.get("kind") == "github":
        return f"https://github.com/{sk['repo']}/tree/{sk['ref']}/{sk['path']}".rstrip("/")
    if sk.get("kind") == "local":
        return str(Path("/opt/modstudio") / sk["path"])
    raise SystemExit(f"skill {sk.get('name')}: unsupported kind {sk.get('kind')}")


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(root).as_posix().encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def main() -> int:
    claude_dir = SEED / "claude"
    home = SEED / "home"
    claude_dir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(home), CLAUDE_CONFIG_DIR=str(claude_dir), DISABLE_AUTOUPDATER="1",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_TELEMETRY="1")
    version = run([REAL_CLAUDE, "--version"], env).stdout.strip()

    mcp_cfg = json.loads((CONFIG / "mcp.json").read_text(encoding="utf-8"))
    manifest: dict = {"claude_code_version": version, "mcp": {}, "skills": []}
    for name, s in mcp_cfg["servers"].items():
        cmd, srv_env = mcp_probe.server_command(name, mcp_cfg)
        argv = [REAL_CLAUDE, "mcp", "add", "--scope", "user", name]
        for key in ("JAVA_HOME", "CACHE_DIR"):
            argv += ["-e", f"{key}={srv_env[key]}"]
        argv += ["-e", f"PATH={srv_env['JAVA_HOME']}/bin:/opt/modstudio/npm/bin:/usr/local/bin:/usr/bin:/bin"]
        for k, v in s.get("env", {}).items():
            argv += ["-e", f"{k}={v}"]
        run([REAL_CLAUDE, "mcp", "remove", "--scope", "user", name], env, check=False)
        run(argv + ["--", *cmd], env)
        get = run([REAL_CLAUDE, "mcp", "get", name], env)
        lst = run([REAL_CLAUDE, "mcp", "list"], env, check=False, timeout=240)
        probe = mcp_probe.probe(name, mcp_cfg)
        if not probe["ok"]:
            raise SystemExit(f"MCP {name} handshake failed: {probe.get('error')} {probe.get('stderr_tail')}")
        manifest["mcp"][name] = {
            "package": s["package"], "version": s["version"], "tarball": s.get("tarball") or None,
            "serverInfo": probe.get("serverInfo"), "protocolVersion": probe.get("protocolVersion"),
            "tools": probe["tools"],
            "game_test": mcp_probe.game_test_status(probe["tools"], s),
            "claude_mcp_get": get.stdout[-2000:],
            "claude_mcp_list": lst.stdout[-2000:],
            "claude_mcp_list_connected": ("Connected" in lst.stdout) or ("✓" in lst.stdout),
        }
        print(f"MCP {name}: {len(probe['tools'])} tools; game_test={manifest['mcp'][name]['game_test']}")

    # Where did `claude mcp add --scope user` write? Record it instead of assuming.
    candidates = [claude_dir / ".claude.json", home / ".claude.json"]
    written = [str(p) for p in candidates if p.exists() and "mcpServers" in p.read_text(encoding="utf-8")]
    if not written:
        raise SystemExit("could not locate the user-scope MCP config written by `claude mcp add`")
    manifest["user_config_file"] = written[0]
    manifest["user_config_relative_to"] = "CLAUDE_CONFIG_DIR" if written[0].startswith(str(claude_dir)) else "HOME"

    skills_lock = json.loads((CONFIG / "skills.lock.json").read_text(encoding="utf-8"))
    skills_bin = "/opt/modstudio/npm/bin/skills"
    manifest["project_skills"] = []
    for sk in skills_lock.get("skills", []):
        source = skill_source(sk)
        if sk.get("scope", "global") == "global":
            run([skills_bin, "add", source, "--skill", sk["name"], "-a", "claude-code", "-g", "-y", "--copy"], env, timeout=600)
            target = claude_dir / "skills" / sk["name"]
            entry_list = manifest["skills"]
        else:
            # Project scope: install into a scratch project, keep a real copy in the seed;
            # runner.task copies it into /workspace/.claude/skills for matching projects.
            scratch = SEED / "project-scratch"
            scratch.mkdir(exist_ok=True)
            cp = subprocess.run([skills_bin, "add", source, "--skill", sk["name"], "-a", "claude-code", "-y", "--copy"],
                                env=env, cwd=scratch, capture_output=True, text=True, timeout=600)
            print(cp.stdout[-2000:], cp.stderr[-2000:])
            if cp.returncode != 0:
                raise SystemExit(f"skills add failed for {sk['name']}")
            target = SEED / "project-skills" / sk["name"]
            shutil.copytree(scratch / ".claude" / "skills" / sk["name"], target, symlinks=False)
            shutil.rmtree(scratch)
            entry_list = manifest["project_skills"]
        if not (target / "SKILL.md").is_file() or target.is_symlink():
            raise SystemExit(f"skill {sk['name']} not installed as a real directory at {target}")
        entry_list.append({"name": sk["name"], "source": source, "ref": sk.get("ref"), "projects": sk.get("projects", ["*"]),
                           "hash": tree_hash(target)})

    (claude_dir / "settings.json").write_text(json.dumps(platform_settings(), indent=2), encoding="utf-8")
    (SEED / "mcp-tools.json").write_text(json.dumps(manifest["mcp"], ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["seed_hash"] = tree_hash(claude_dir)
    (SEED / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print("seed ready:", manifest["seed_hash"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
