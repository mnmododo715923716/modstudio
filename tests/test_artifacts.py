import json
import os
import time
import zipfile

import pytest

from conftest import make_fabric_jar, make_forge_jar
from msshared import jarcheck, resources
from msshared.profiles import load_profiles
from msshared.safezip import SafeZip, ZipLimitError, ZipLimits
from runner.build import select_artifact

PROFILES = load_profiles(os.path.join(os.path.dirname(__file__), "..", "profiles"))


def test_forge_jar_valid(tmp_path):
    r = jarcheck.inspect_jar(make_forge_jar(tmp_path / "a.jar"), PROFILES["forge-1.20.1"], "orepro", "0.1.0")
    assert r["ok"], r["errors"]
    assert r["metadata"]["mod_id"] == "orepro" and r["sha256"] and r["stats"]["class_major_max"] == 61


@pytest.mark.parametrize("kwargs,needle", [
    ({"mod_id": "other"}, "modId=orepro"),
    ({"annotate": False}, "@Mod"),
    ({"major": 65}, "高于游戏运行 Java 17"),
    ({"version": "${file.jarVersion}"}, "占位符"),
])
def test_forge_jar_rejections(tmp_path, kwargs, needle):
    r = jarcheck.inspect_jar(make_forge_jar(tmp_path / "a.jar", **kwargs), PROFILES["forge-1.20.1"], "orepro")
    assert not r["ok"] and any(needle in e for e in r["errors"]), r["errors"]


def test_metadata_version_must_match_project(tmp_path):
    r = jarcheck.inspect_jar(make_forge_jar(tmp_path / "a.jar", version="9.9.9"), PROFILES["forge-1.20.1"], "orepro", "0.1.0")
    assert not r["ok"] and any("不一致" in e for e in r["errors"])


def test_neoforge_metadata_path(tmp_path):
    r = jarcheck.inspect_jar(make_forge_jar(tmp_path / "a.jar", loader="neoforge", major=65), PROFILES["neoforge-1.21.1"], "orepro")
    assert r["ok"], r["errors"]
    # A Forge-style jar is not a NeoForge jar
    r2 = jarcheck.inspect_jar(make_forge_jar(tmp_path / "b.jar"), PROFILES["neoforge-1.21.1"], "orepro")
    assert not r2["ok"]


def test_fabric_dev_jar_with_mojang_names_is_rejected(tmp_path):
    assert jarcheck.inspect_jar(make_fabric_jar(tmp_path / "ok.jar"), PROFILES["fabric-1.20.1"], "orepro")["ok"]
    r = jarcheck.inspect_jar(make_fabric_jar(tmp_path / "dev.jar", named_refs=True), PROFILES["fabric-1.20.1"], "orepro")
    assert not r["ok"] and any("未 remap" in e for e in r["errors"])


def test_fabric_missing_entrypoint_class(tmp_path):
    p = tmp_path / "x.jar"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("fabric.mod.json", json.dumps({"schemaVersion": 1, "id": "orepro", "version": "1", "entrypoints": {"main": ["com.x.Missing"]},
                                                  "depends": {"fabricloader": "*", "minecraft": "*"}}))
        z.writestr("com/x/Other.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x3d")
    r = jarcheck.inspect_jar(p, PROFILES["fabric-1.20.1"], "orepro")
    assert any("com.x.Missing" in e for e in r["errors"])


def test_not_a_zip_is_reported(tmp_path):
    p = tmp_path / "x.jar"
    p.write_bytes(b"not a zip")
    r = jarcheck.inspect_jar(p, PROFILES["forge-1.20.1"], "orepro")
    assert not r["ok"] and "拒绝" in r["errors"][0]


def _touch(p, mtime):
    p.write_bytes(b"x")
    os.utime(p, (mtime, mtime))


def test_artifact_selection_rules(tmp_path):
    prof = PROFILES["fabric-1.20.1"]
    libs = tmp_path / "build" / "libs"
    libs.mkdir(parents=True)
    started = time.time()
    _touch(libs / "orepro-0.1.0-sources.jar", started + 1)
    _touch(libs / "orepro-0.1.0-dev.jar", started + 1)
    _touch(libs / "orepro-0.0.9.jar", started - 3600)  # left over from an older build
    jar, why, extra = select_artifact(tmp_path, prof, started)
    assert jar is None and why == "no_artifact"
    _touch(libs / "orepro-0.1.0.jar", started + 1)
    jar, why, stale = select_artifact(tmp_path, prof, started)
    assert jar.name == "orepro-0.1.0.jar" and "orepro-0.0.9.jar" in stale
    _touch(libs / "orepro-0.1.0-extra.jar", started + 1)
    jar, why, cands = select_artifact(tmp_path, prof, started)
    assert jar is None and why == "ambiguous_artifact" and len(cands) == 2


def test_safezip_rejects_traversal_absolute_and_symlinks(tmp_path):
    for name in ("../evil.txt", "/abs.txt", "C:/win.txt", "a\\b.txt", "ok/../../up.txt"):
        if "\\" in name and os.sep == "\\":
            continue  # on Windows, zipfile itself rewrites '\' to '/' when reading (harmless); Linux keeps it and we reject
        p = tmp_path / "t.zip"
        info = zipfile.ZipInfo("placeholder")
        info.filename = name  # bypass zipfile's own os.sep normalisation on Windows
        with zipfile.ZipFile(p, "w") as z:
            z.writestr(info, "x")
        with pytest.raises(ZipLimitError):
            SafeZip(p)
    p = tmp_path / "link.zip"
    with zipfile.ZipFile(p, "w") as z:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        z.writestr(info, "/etc/passwd")
    with pytest.raises(ZipLimitError):
        SafeZip(p)


def test_safezip_limits(tmp_path):
    p = tmp_path / "many.zip"
    with zipfile.ZipFile(p, "w") as z:
        for i in range(30):
            z.writestr(f"f{i}", "x")
    with pytest.raises(ZipLimitError):
        SafeZip(p, ZipLimits(max_entries=10))
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("zeros", b"\0" * (8 * 1024 * 1024))
    with pytest.raises(ZipLimitError):
        SafeZip(bomb)
    ok = tmp_path / "ok.zip"
    with zipfile.ZipFile(ok, "w") as z:
        z.writestr("top/a/b.txt", "hi")
    with SafeZip(ok) as sz:
        out = sz.extract_all(tmp_path / "out", strip_prefix="top/")
    assert (tmp_path / "out" / "a" / "b.txt").read_text() == "hi" and len(out) == 1


def _png(w, h, alpha=True):
    from PIL import Image
    import io
    b = io.BytesIO()
    Image.new("RGBA" if alpha else "RGB", (w, h)).save(b, "PNG")
    return b.getvalue()


def entries(d):
    return {k: (lambda v=v: v) for k, v in d.items()}


def test_resource_validation_references_and_formats():
    prof = PROFILES["forge-1.20.1"]
    e = entries({
        "assets/orepro/textures/block/machine.png": _png(16, 16),
        "assets/orepro/textures/block/anim.png": _png(16, 64),
        "assets/orepro/textures/block/anim.png.mcmeta": b'{"animation":{"frametime":2,"frames":[0,1,7]}}',
        "assets/orepro/textures/item/wide.png": _png(32, 16),
        "assets/orepro/models/block/machine.json": b'{"parent":"minecraft:block/cube_all","textures":{"all":"orepro:block/machine"}}',
        "assets/orepro/models/block/broken.json": b'{"parent":"orepro:block/nope","textures":{"all":"orepro:block/missing"}}',
        "assets/orepro/models/item/dep.json": b'{"parent":"item/generated","textures":{"layer0":"fabric:item/x","layer1":"mysterymod:item/y"}}',
        "assets/orepro/blockstates/machine.json": b'{"variants":{"":{"model":"orepro:block/machine"}}}',
        "assets/orepro/lang/en_us.json": b'{"block.orepro.machine":"Machine"}',
        "assets/orepro/textures/block/Bad.png": _png(16, 16),
        "data/orepro/recipe/x.json": b"{}",
    })
    rep = resources.validate(e, mod_id="orepro", profile=prof, declared_namespaces=["forge", "minecraft"])
    msgs = [(f.level, f.path, f.msg) for f in rep.findings]
    errs = [m for m in msgs if m[0] == "error"]
    assert any("帧索引 7" in m[2] for m in errs)
    assert any("wide.png" in m[1] and "非正方形" in m[2] for m in errs)
    assert any("orepro:block/missing" in m[2] for m in errs) and any("orepro:block/nope" in m[2] for m in errs)
    assert any("Bad.png" in m[1] for m in errs)
    assert any("recipe" in m[2] and "recipes" in m[2] for m in errs), "1.20.1 needs plural data dirs"
    assert any(m[0] == "warning" and "mysterymod" in m[2] for m in msgs)
    assert not any("fabric:item/x" in m[2] and m[0] == "error" for m in msgs), "declared/known dependency namespaces are external"
    assert any(m[0] == "warning" and "物品模型" in m[2] for m in msgs)
    assert not rep.ok


def test_resource_validation_is_version_aware():
    good_121 = entries({"data/orepro/recipe/x.json": b"{}", "data/orepro/tags/block/y.json": b"{}"})
    assert resources.validate(good_121, mod_id="orepro", profile=PROFILES["neoforge-1.21.1"]).ok
    bad_121 = entries({"data/orepro/recipes/x.json": b"{}", "data/orepro/tags/blocks/y.json": b"{}"})
    rep = resources.validate(bad_121, mod_id="orepro", profile=PROFILES["neoforge-1.21.1"])
    assert len([f for f in rep.findings if f.level == "error"]) == 2
