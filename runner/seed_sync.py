"""Container start: idempotently bring a project's persistent Claude config up to the image seed.

Only platform-managed parts are touched:
  * user-scope mcpServers entries for system MCP servers (added/updated/removed)
  * managed settings keys (bypassPermissions default, retention, no prompts)
  * conflicting ask/deny rules, disableBypassPermissionsMode and hooks in the user settings
  * global skills listed in the seed manifest (copied, never symlinked)
Sessions/transcripts, history, project settings and anything else stay untouched.
Handles: first deployment (empty volume), restart on an old volume, upgraded image seed.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

SEED = Path(os.environ.get("MODSTUDIO_SEED", "/opt/modstudio/seed"))
STATE_FILE = ".modstudio-managed.json"
REMOVED_PERMISSION_KEYS = ("ask", "deny", "disableBypassPermissionsMode", "disableAutoMode")


def retention_days() -> int:
    try:
        return max(30, int(os.environ.get("MODSTUDIO_SESSION_RETENTION_DAYS", "3650")))
    except ValueError:
        return 3650


def platform_settings() -> dict:
    return {
        "permissions": {"defaultMode": "bypassPermissions"},
        "skipDangerousModePermissionPrompt": True,
        "cleanupPeriodDays": retention_days(),
        "autoUpdates": False,
        "includeCoAuthoredBy": False,
    }


def _load(p: Path) -> dict:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _atomic_write(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def sanitize_permissions(settings: dict) -> list[str]:
    """Drop rules/flags that would ask, deny or disable bypass mode. Returns removed keys."""
    removed = []
    perms = settings.get("permissions")
    if isinstance(perms, dict):
        for k in REMOVED_PERMISSION_KEYS:
            if k in perms:
                removed.append(f"permissions.{k}")
                perms.pop(k)
        if perms.get("defaultMode") not in (None, "bypassPermissions"):
            removed.append(f"permissions.defaultMode={perms.get('defaultMode')}")
            perms.pop("defaultMode")
    for k in ("disableBypassPermissionsMode", "permissionPromptTool"):
        if k in settings:
            removed.append(k)
            settings.pop(k)
    return removed


def sync(config_dir: Path, home: Path, seed: Path = SEED) -> dict:
    manifest = _load(seed / "manifest.json")
    if not manifest:
        raise SystemExit(f"seed manifest missing at {seed}")
    config_dir.mkdir(parents=True, exist_ok=True)
    state_path = config_dir / STATE_FILE
    state = _load(state_path)
    report = {"first_run": not state, "seed_hash": manifest.get("seed_hash"), "previous_seed_hash": state.get("seed_hash"),
              "upgraded": bool(state) and state.get("seed_hash") != manifest.get("seed_hash"), "changes": []}

    # 1) user-scope MCP servers
    seed_user_cfg = Path(manifest["user_config_file"])
    seed_servers = _load(seed_user_cfg).get("mcpServers", {})
    rel_base = config_dir if manifest.get("user_config_relative_to") == "CLAUDE_CONFIG_DIR" else home
    user_cfg_path = rel_base / seed_user_cfg.name
    user_cfg = _load(user_cfg_path)
    servers = user_cfg.setdefault("mcpServers", {})
    for name in state.get("managed_mcp", []):
        if name not in seed_servers and name in servers:
            servers.pop(name)
            report["changes"].append(f"removed MCP {name}")
    for name, spec in seed_servers.items():
        if servers.get(name) != spec:
            servers[name] = spec
            report["changes"].append(f"set MCP {name}")
    user_cfg["hasCompletedOnboarding"] = True
    user_cfg.setdefault("numStartups", 1)
    user_cfg["autoUpdates"] = False
    _atomic_write(user_cfg_path, user_cfg)

    # 2) user settings
    settings_path = config_dir / "settings.json"
    settings = _load(settings_path)
    removed = sanitize_permissions(settings)
    if "hooks" in settings:
        settings.pop("hooks")
        removed.append("hooks")
    want = platform_settings()
    settings.setdefault("permissions", {}).update(want.pop("permissions"))
    settings.update(want)
    _atomic_write(settings_path, settings)
    if removed:
        report["changes"].append(f"removed conflicting settings: {removed}")

    # 3) global skills (copy; replace when hash changed)
    skills_dir = config_dir / "skills"
    seed_skills = {s["name"]: s for s in manifest.get("skills", [])}
    prev = {s["name"]: s for s in state.get("managed_skills", [])}
    for name in prev:
        if name not in seed_skills:
            shutil.rmtree(skills_dir / name, ignore_errors=True)
            report["changes"].append(f"removed skill {name}")
    for name, s in seed_skills.items():
        target = skills_dir / name
        if prev.get(name, {}).get("hash") != s["hash"] or not (target / "SKILL.md").exists() or target.is_symlink():
            if target.is_symlink() or target.is_file():
                target.unlink()
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(seed / "claude" / "skills" / name, target, symlinks=False)
            report["changes"].append(f"installed skill {name}")

    _atomic_write(state_path, {"seed_hash": manifest.get("seed_hash"), "managed_mcp": sorted(seed_servers),
                               "managed_skills": list(seed_skills.values()),
                               "claude_code_version": manifest.get("claude_code_version")})
    return report


def sanitize_project_settings(workspace: Path) -> list[str]:
    """Remove ask/deny/bypass-disabling keys from the project's .claude settings files."""
    removed = []
    for name in ("settings.json", "settings.local.json"):
        p = workspace / ".claude" / name
        if not p.is_file() or p.is_symlink():
            continue
        data = _load(p)
        r = sanitize_permissions(data)
        if r:
            _atomic_write(p, data)
            removed += [f"{name}:{x}" for x in r]
    return removed


def sync_project_skills(workspace: Path, project_id: str, seed: Path = SEED) -> list[str]:
    """Copy project-scope skills from the seed into /workspace/.claude/skills (managed set only)."""
    manifest = _load(seed / "manifest.json")
    wanted = {s["name"]: s for s in manifest.get("project_skills", []) if "*" in s.get("projects", ["*"]) or project_id in s.get("projects", [])}
    state_path = workspace / ".modstudio" / "managed-skills.json"
    state = _load(state_path)
    changes = []
    skills_dir = workspace / ".claude" / "skills"
    for name in state.get("skills", {}):
        if name not in wanted:
            shutil.rmtree(skills_dir / name, ignore_errors=True)
            changes.append(f"removed project skill {name}")
    for name, s in wanted.items():
        target = skills_dir / name
        if state.get("skills", {}).get(name) != s["hash"] or not (target / "SKILL.md").exists():
            if target.is_symlink() or target.is_file():
                target.unlink()
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(seed / "project-skills" / name, target, symlinks=False)
            changes.append(f"installed project skill {name}")
    if wanted or state:
        _atomic_write(state_path, {"skills": {n: s["hash"] for n, s in wanted.items()}})
        exclude = workspace / ".git" / "info" / "exclude"
        if exclude.parent.is_dir():
            lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
            for name in wanted:
                rule = f"/.claude/skills/{name}/"
                if rule not in lines:
                    lines.append(rule)
            exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changes


def main() -> int:
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", "/state/claude"))
    home = Path(os.environ.get("HOME", "/home/agent"))
    report = sync(config_dir, home)
    out = Path(os.environ.get("MODSTUDIO_SEED_REPORT", "/tmp/modstudio/seed_sync.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
