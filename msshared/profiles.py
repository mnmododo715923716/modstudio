"""Version profile loading. Profiles are data files in profiles/*.json."""
from __future__ import annotations

import json
from pathlib import Path

STATUS_LABELS = {
    "verified_load": "已验证加载",
    "verified_build": "已验证构建",
    "experimental": "未验证/实验性",
    "unavailable": "暂不可用",
}
REQUIRED_KEYS = ("id", "minecraft", "loader", "loader_version", "status", "template", "gradle", "java", "artifact", "metadata", "resources")
LOADERS = ("forge", "neoforge", "fabric")


class ProfileError(ValueError):
    pass


def load_profiles(directory: str | Path) -> dict[str, dict]:
    directory = Path(directory)
    out: dict[str, dict] = {}
    for pf in sorted(directory.glob("*.json")):
        if pf.name == "planned.json":
            continue
        data = json.loads(pf.read_text(encoding="utf-8"))
        missing = [k for k in REQUIRED_KEYS if k not in data]
        if missing:
            raise ProfileError(f"{pf.name}: missing keys {missing}")
        if data["loader"] not in LOADERS:
            raise ProfileError(f"{pf.name}: unknown loader {data['loader']}")
        if data["status"] not in STATUS_LABELS:
            raise ProfileError(f"{pf.name}: unknown status {data['status']}")
        if data["id"] in out:
            raise ProfileError(f"duplicate profile id {data['id']}")
        if data["id"] != pf.stem:
            raise ProfileError(f"{pf.name}: id must match filename")
        out[data["id"]] = data
    return out


def load_planned(directory: str | Path) -> list[dict]:
    pf = Path(directory) / "planned.json"
    if not pf.exists():
        return []
    return json.loads(pf.read_text(encoding="utf-8")).get("planned", [])


def public_view(p: dict, allow_experimental: bool) -> dict:
    """Profile fields shown to web users (no internal paths)."""
    selectable = p["status"] in ("verified_build", "verified_load") or (allow_experimental and p["status"] == "experimental")
    return {
        "id": p["id"],
        "display_name": p.get("display_name", p["id"]),
        "minecraft": p["minecraft"],
        "loader": p["loader"],
        "loader_version": p["loader_version"],
        "status": p["status"],
        "status_label": STATUS_LABELS[p["status"]],
        "game_java": p["java"]["game"],
        "selectable": selectable,
        "verification": p.get("verification"),
        "dependencies": p.get("dependencies", []),
        "install_notes": p.get("game_runtime", {}).get("notes_zh", ""),
    }
