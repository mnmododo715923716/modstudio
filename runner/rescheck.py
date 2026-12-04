"""mcres — validate the project's resources (or a JAR) against its version profile.

  mcres                 check src/*/resources of the project in the current directory
  mcres --jar FILE      check a built jar (metadata + resources)
Exit code 1 when errors are found.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from msshared import jarcheck, resources
from msshared.profiles import load_profiles

PROFILES = Path("/opt/modstudio/profiles")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mcres")
    ap.add_argument("--jar")
    ap.add_argument("--root", default=".")
    ap.add_argument("--profiles", default=str(PROFILES))
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    meta = json.loads((root / ".modstudio" / "project.json").read_text(encoding="utf-8"))
    profile = load_profiles(a.profiles)[meta["profile_id"]]
    if a.jar:
        out = jarcheck.inspect_jar(a.jar, profile, meta["mod_id"])
        ok = out["ok"]
    else:
        roots = [root / r for r in profile["resources"].get("source_roots", ["src/main/resources"])]
        rep = resources.validate(resources.entries_from_dirs(roots), mod_id=meta["mod_id"], profile=profile,
                                 declared_namespaces=[d["id"] for d in profile.get("dependencies", [])])
        out = rep.as_dict()
        ok = rep.ok
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
