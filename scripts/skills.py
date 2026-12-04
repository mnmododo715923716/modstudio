#!/usr/bin/env python3
"""Admin management of the pinned Skills manifest (config/skills.lock.json).

  python3 scripts/skills.py list                       manifest + what the built dev image contains
  python3 scripts/skills.py add-github NAME --repo OWNER/REPO --ref <40-hex commit> --path skills/NAME
                                       [--scope global|project] [--projects '*'|PID,PID]
  python3 scripts/skills.py add-local NAME --path vendor/skills/NAME [--scope ...]
  python3 scripts/skills.py update NAME --ref <commit>
  python3 scripts/skills.py remove NAME

Sources must be pinned to a commit (verified with `git ls-remote` when possible); the
default manifest is empty. After changes run scripts/build_images.sh: the image build
installs skills with the pinned skills CLI in copy mode, and each task container syncs
them idempotently into the project's config dir (global) or /workspace/.claude/skills
(project scope) without touching other skills.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "config" / "skills.lock.json"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def load() -> dict:
    return json.loads(LOCK.read_text(encoding="utf-8"))


def save(d: dict) -> None:
    LOCK.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_github(repo: str, ref: str) -> str:
    try:
        cp = subprocess.run(["git", "ls-remote", f"https://github.com/{repo}.git"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unverified ({exc})"
    if cp.returncode != 0:
        raise SystemExit(f"cannot reach https://github.com/{repo}: {cp.stderr.strip()[:200]}")
    if ref in cp.stdout:
        return "ref is a branch/tag head"
    # A commit not at a ref head cannot be checked by ls-remote; the image build will fail if it is wrong.
    return "repository reachable; commit checked at image build"


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    g = sub.add_parser("add-github")
    g.add_argument("name"); g.add_argument("--repo", required=True); g.add_argument("--ref", required=True); g.add_argument("--path", required=True)
    g.add_argument("--scope", choices=["global", "project"], default="global"); g.add_argument("--projects", default="*")
    loc = sub.add_parser("add-local")
    loc.add_argument("name"); loc.add_argument("--path", required=True)
    loc.add_argument("--scope", choices=["global", "project"], default="global"); loc.add_argument("--projects", default="*")
    u = sub.add_parser("update"); u.add_argument("name"); u.add_argument("--ref", required=True)
    r = sub.add_parser("remove"); r.add_argument("name")
    a = ap.parse_args()
    d = load()
    skills = d.setdefault("skills", [])
    if a.cmd == "list":
        print(json.dumps(skills, ensure_ascii=False, indent=2) if skills else "manifest is empty (no verified skill sources configured)")
        try:
            image = "modstudio-devenv:latest"
            cp = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", image, "/opt/modstudio/seed/manifest.json"],
                                capture_output=True, text=True, timeout=120)
            m = json.loads(cp.stdout)
            print("in image:", [s["name"] for s in m.get("skills", [])], "project-scope:", [s["name"] for s in m.get("project_skills", [])])
        except Exception as exc:
            print("(could not read image manifest:", exc, ")")
        return 0
    if a.cmd in ("add-github", "add-local"):
        if not NAME_RE.match(a.name):
            raise SystemExit("invalid skill name")
        if any(s["name"] == a.name for s in skills):
            raise SystemExit(f"{a.name} already in manifest; use update/remove")
        entry = {"name": a.name, "scope": a.scope, "projects": a.projects.split(",") if a.projects != "*" else ["*"], "added": time.strftime("%Y-%m-%d")}
        if a.cmd == "add-github":
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", a.repo) or not SHA_RE.match(a.ref):
                raise SystemExit("--repo must be OWNER/REPO and --ref a full 40-hex commit sha")
            entry.update({"kind": "github", "repo": a.repo, "ref": a.ref, "path": a.path.strip("/"), "verification": verify_github(a.repo, a.ref)})
        else:
            p = (ROOT / a.path).resolve()
            if ROOT not in p.parents or not (p / "SKILL.md").is_file():
                raise SystemExit("--path must be a directory inside the repo containing SKILL.md (e.g. vendor/skills/NAME)")
            entry.update({"kind": "local", "path": p.relative_to(ROOT).as_posix()})
        skills.append(entry)
    elif a.cmd == "update":
        e = next((s for s in skills if s["name"] == a.name), None)
        if not e or e.get("kind") != "github":
            raise SystemExit("no such github skill")
        if not SHA_RE.match(a.ref):
            raise SystemExit("--ref must be a 40-hex commit sha")
        e["ref"] = a.ref
        e["verification"] = verify_github(e["repo"], a.ref)
    elif a.cmd == "remove":
        before = len(skills)
        d["skills"] = [s for s in skills if s["name"] != a.name]
        if len(d["skills"]) == before:
            raise SystemExit("no such skill")
    save(d)
    print("manifest updated; rebuild the dev image with scripts/build_images.sh (new tasks then sync the change)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
