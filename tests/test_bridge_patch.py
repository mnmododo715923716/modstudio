import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import patch_mcp_bridge as pb  # noqa: E402

PKG = pb.COMMON_PKG

TWO_FILES = """header text is ignored
--- a/src/A.java
+++ b/src/A.java
@@ -1,3 +1,4 @@
 class A {
+    int x;
     void f() {}
 }
--- a/src/B.java
+++ b/src/B.java
@@ -2,2 +2,2 @@
-    old();
+    fixed();
 }
"""


def test_unified_diff_applies_strictly_across_files():
    files = {"src/A.java": "class A {\n    void f() {}\n}\n", "src/B.java": "void g() {\n    old();\n}\n"}
    out = pb.apply_unified_diff(files, TWO_FILES)
    assert out["src/A.java"] == "class A {\n    int x;\n    void f() {}\n}\n"
    assert out["src/B.java"] == "void g() {\n    fixed();\n}\n"
    with pytest.raises(pb.PatchError, match="does not match"):
        pb.apply_unified_diff({**files, "src/B.java": "void g() {\n    other();\n}\n"}, TWO_FILES)
    with pytest.raises(pb.PatchError, match="not among the pinned sources"):
        pb.apply_unified_diff({"src/A.java": files["src/A.java"]}, TWO_FILES)


def _jar(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(zipfile.ZipInfo(name, date_time=(2025, 1, 2, 3, 4, 6)), data)
    return path


def test_rewrite_jar_replaces_only_the_patched_classes(tmp_path):
    upstream = _jar(tmp_path / "up.jar", {
        "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
        PKG + "Other.class": b"other",
        PKG + "ScreenshotHelper.class": b"old",
        PKG + "ScreenshotHelper$1.class": b"old inner",
        PKG + "ScreenshotHelperExtra.class": b"not an inner class",
        "assets/mcpmod/lang/en_us.json": b"{}",
    })
    new = {PKG + "ScreenshotHelper.class": b"new", PKG + "ScreenshotHelper$2.class": b"new inner"}
    a, b = tmp_path / "a.jar", tmp_path / "b.jar"
    pb.rewrite_jar(upstream, a, new, ["ScreenshotHelper"], "note\n")
    pb.rewrite_jar(upstream, b, new, ["ScreenshotHelper"], "note\n")
    assert a.read_bytes() == b.read_bytes()  # deterministic
    with zipfile.ZipFile(a) as z:
        names = z.namelist()
        assert names == ["META-INF/MANIFEST.MF", PKG + "Other.class", PKG + "ScreenshotHelper$2.class",
                         PKG + "ScreenshotHelper.class", PKG + "ScreenshotHelperExtra.class",
                         "assets/mcpmod/lang/en_us.json", "META-INF/modstudio-patch.txt"]
        assert z.read(PKG + "ScreenshotHelper.class") == b"new"
        assert z.read(PKG + "ScreenshotHelperExtra.class") == b"not an inner class"
        assert z.getinfo(PKG + "ScreenshotHelper.class").date_time == (2025, 1, 2, 3, 4, 6)
    with pytest.raises(pb.PatchError):
        pb.rewrite_jar(upstream, tmp_path / "c.jar", new, ["Missing"], "")


def test_class_release_follows_the_jar(tmp_path):
    header = bytes.fromhex("cafebabe00000041")  # major 65 = Java 21
    jar = _jar(tmp_path / "j.jar", {PKG + "ScreenshotHelper.class": header + b"\0" * 8})
    with zipfile.ZipFile(jar) as z:
        assert pb.class_release(z, "ScreenshotHelper") == 21


def test_vendored_patch_matches_config():
    server = json.loads((ROOT / "config" / "mcp.json").read_text(encoding="utf-8"))["servers"]["minecraft-mod"]
    patch_cfg = server["game_mod_patch"]
    data = (ROOT / patch_cfg["patch"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == patch_cfg["patch_sha256"]
    touched = set(re.findall(r"^\+\+\+ b/(\S+)$", data.decode("utf-8"), re.M))
    assert touched == set(patch_cfg["sources"])  # only pinned upstream files
    assert re.fullmatch(r"[0-9a-f]{40}", patch_cfg["commit"])
    for key, jar in server["game_mod_jars"].items():
        assert re.fullmatch(r"[0-9a-f]{64}", jar["upstream"]["sha256"]), key
        assert jar["upstream"]["url"].startswith("https://github.com/langyo/minecraft-mod-mcp/releases/download/v0.4.20/")
        assert re.fullmatch(r"[0-9a-f]{64}", jar["sha256"]), f"{key}: patched jar sha256 not pinned"


def test_fetch_templates_without_patch_installs_the_upstream_jars(tmp_path, monkeypatch):
    import fetch_templates
    got = []
    monkeypatch.setattr(fetch_templates, "fetch", lambda url, dest, sha: got.append((url, dest.name, sha)))
    cfg = {"game_mod_jars": {"1.20.1-forge": {"sha256": "x", "upstream": {"url": "https://u/1.jar", "sha256": "s"}}}}
    assert fetch_templates.fetch_game_mod_jars("m", cfg, tmp_path, ROOT, Path("/opt/jdk/21")) == 1
    assert got == [("https://u/1.jar", "1.20.1-forge.jar", "s")]
