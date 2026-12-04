"""Forge 1.7.10 profile: mcmod.info JAR checks, legacy resource rules, mcart legacy mode, project init."""
import json
import zipfile
from pathlib import Path

import pytest

from conftest import fake_class
from msshared import jarcheck, resources
from msshared.profiles import load_profiles

ROOT = Path(__file__).resolve().parent.parent
PROFILES = load_profiles(ROOT / "profiles")
P = PROFILES["forge-1.7.10"]
MARKER = b"Lcpw/mods/fml/common/Mod;"


def mcmod(mod_id="orepro", version="0.1.0", mc="1.7.10", bare_list=False):
    entry = {"modid": mod_id, "name": "Ore Pro", "version": version, "mcversion": mc, "authorList": ["a"]}
    return json.dumps([entry] if bare_list else {"modListVersion": 2, "modList": [entry]})


def make_jar(path, mod_id="orepro", info=None, major=52, annotate=True, files=None):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        if info is not False:
            z.writestr("mcmod.info", info if info is not None else mcmod(mod_id))
        z.writestr(f"com/x/{mod_id}/OreproMod.class", fake_class(MARKER if annotate else b"", major, mod_id.encode()))
        z.writestr(f"assets/{mod_id}/lang/en_US.lang", "tile.orepro.crusher.name=Crusher\n")
        for name, data in (files or {}).items():
            z.writestr(name, data)
    return path


def test_profile_is_loadable_and_targets_java_8():
    assert P["loader"] == "forge" and P["metadata"]["format"] == "forge_mcmod_info" and P["java"]["game"] == 8
    assert "clean" not in P["gradle"]["tasks"] and P["gradle"]["tasks"][-1] == "build"  # clean re-decompiles Minecraft (12-20 min)


def test_valid_1710_jar(tmp_path):
    r = jarcheck.inspect_jar(make_jar(tmp_path / "a.jar"), P, "orepro", "0.1.0")
    assert r["ok"], r["errors"]
    assert r["metadata"]["mod_id"] == "orepro" and r["metadata"]["version"] == "0.1.0"
    assert r["entry_classes"] == ["com.x.orepro.OreproMod"]
    assert jarcheck.inspect_jar(make_jar(tmp_path / "b.jar", info=mcmod(bare_list=True)), P, "orepro")["ok"]  # old bare-list form


@pytest.mark.parametrize("kwargs,needle", [
    ({"info": False}, "缺少模组元数据 mcmod.info"),
    ({"info": mcmod("other")}, "没有 modid=orepro"),
    ({"info": mcmod(version="${modVersion}")}, "未展开的占位符"),
    ({"info": mcmod(mc="1.12.2")}, "mcversion=1.12.2"),
    ({"annotate": False}, "cpw.mods.fml.common.Mod"),
    ({"major": 61}, "高于游戏运行 Java 8"),  # Java 17 bytecode cannot load on the 1.7.10 Java 8 runtime
])
def test_1710_jar_rejections(tmp_path, kwargs, needle):
    r = jarcheck.inspect_jar(make_jar(tmp_path / "a.jar", **kwargs), P, "orepro")
    assert not r["ok"] and any(needle in e for e in r["errors"]), r["errors"]


def test_1710_version_must_match_project(tmp_path):
    r = jarcheck.inspect_jar(make_jar(tmp_path / "a.jar", info=mcmod(version="ec38b19")), P, "orepro", "0.1.0")
    assert any("与项目设定 0.1.0 不一致" in e for e in r["errors"])


def _entries(files):
    return {k: (lambda v=v: v if isinstance(v, bytes) else v.encode()) for k, v in files.items()}


def test_legacy_resource_rules():
    from test_artifacts import _png as png
    ok = resources.validate(_entries({
        "assets/orepro/lang/en_US.lang": "# comment\ntile.orepro.crusher.name=Crusher\n\n",
        "assets/orepro/lang/zh_CN.lang": "tile.orepro.crusher.name=粉碎机\n",
        "assets/orepro/textures/blocks/crusher.png": png(16, 16),
        "assets/orepro/textures/items/dust.png": png(16, 16),
    }), mod_id="orepro", profile=P)
    assert ok.ok and ok.stats["lang"] == 2 and ok.stats["textures"] == 2, ok.as_dict()
    assert not [f for f in ok.findings if f.level == "warning"], ok.as_dict()

    bad = resources.validate(_entries({
        "assets/orepro/lang/en_us.lang": "tile.x.name=X\n",  # 1.7.10 only loads ll_CC.lang
        "assets/orepro/lang/zh_CN.lang": "this line has no equals sign\n",
        "assets/orepro/lang/en_us.json": "{}",
        "assets/orepro/models/block/crusher.json": "{}",
        "assets/orepro/textures/block/crusher.png": png(16, 16),
        "data/orepro/recipes/x.json": "{}",
    }), mod_id="orepro", profile=P)
    msgs = {(f.level, f.path): f.msg for f in bad.findings}
    assert msgs[("error", "assets/orepro/lang/en_us.lang")].startswith("1.7.10 的语言文件名")
    assert "不是 键=值" in msgs[("error", "assets/orepro/lang/zh_CN.lang")]
    for path in ("assets/orepro/lang/en_us.json", "assets/orepro/models/block/crusher.json",
                 "assets/orepro/textures/block/crusher.png", "data/orepro/recipes/x.json"):
        assert ("warning", path) in msgs, path
    # the same upper-case lang name is still an error for a modern profile
    modern = resources.validate(_entries({"assets/orepro/lang/en_US.lang": "a=b\n"}), mod_id="orepro", profile=PROFILES["forge-1.20.1"])
    assert not modern.ok


@pytest.fixture()
def legacy_project(tmp_path, monkeypatch):
    (tmp_path / ".modstudio").mkdir()
    (tmp_path / ".modstudio" / "project.json").write_text(json.dumps({"mod_id": "orepro", "profile_id": "forge-1.7.10", "minecraft": "1.7.10"}))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_mcart_legacy_layout(legacy_project, capsys):
    from runner import arttool
    a = legacy_project / "src/main/resources/assets/orepro"
    assert arttool.main(["texture", "item", "tin_dust", "--shape", "dust", "--palette", "tin"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["texture"] == "orepro:tin_dust" and (a / "textures/items/tin_dust.png").is_file()
    assert arttool.main(["texture", "block", "tin_block", "--palette", "tin"]) == 0
    assert (a / "textures/blocks/tin_block.png").is_file()
    capsys.readouterr()
    assert arttool.main(["machine", "crusher", "--frames", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["faces"]["front"] == "orepro:crusher_front"
    assert (a / "textures/blocks/crusher_front.png").is_file() and (a / "textures/blocks/crusher_front_on.png.mcmeta").is_file()
    assert arttool.main(["lang", "set", "tile.orepro.tin_block.name", "Tin Block", "--zh", "锡块"]) == 0
    assert arttool.main(["lang", "set", "tile.orepro.tin_block.name", "Block of Tin"]) == 0  # replaces the line
    assert (a / "lang/en_US.lang").read_text(encoding="utf-8") == "tile.orepro.tin_block.name=Block of Tin\n"
    assert (a / "lang/zh_CN.lang").read_text(encoding="utf-8") == "tile.orepro.tin_block.name=锡块\n"
    with pytest.raises(SystemExit) as e:
        arttool.main(["models", "block", "tin_block"])
    assert "setBlockTextureName" in str(e.value)
    rep = resources.validate(resources.entries_from_dirs([legacy_project / "src/main/resources"]), mod_id="orepro", profile=P)
    assert rep.ok and not [f for f in rep.findings if f.level == "warning"], rep.as_dict()


def test_devguide_uses_legacy_wording():
    from runner import devguide
    text = devguide.render(P, {"mod_id": "orepro", "package": "com.x.orepro", "main_class": "OreproMod"}, {}, {"available": False, "reason": "x"},
                           {"display": ":99"}, {"task_id": "t" * 8})
    assert "en_US.lang" in text and "GameRegistry" in text and "mcart models" not in text and "data/<ns>/recipes" not in text
    modern = devguide.render(PROFILES["forge-1.20.1"], {"mod_id": "orepro", "package": "com.x.orepro", "main_class": "OreproMod"}, {},
                             {"available": False, "reason": "x"}, {"display": ":99"}, {"task_id": "t" * 8})
    assert "mcart models block" in modern and "data/<ns>/recipes" in modern


def test_mcp_server_patch_is_pinned_and_referenced():
    cfg = json.loads((ROOT / "config" / "mcp.json").read_text(encoding="utf-8"))["servers"]["minecraft-mod"]
    patch = json.loads((ROOT / cfg["server_patch"]).read_text(encoding="utf-8"))
    assert patch["package"] == cfg["package"] and patch["version"] == cfg["version"]
    for f in patch["files"]:
        assert f["file"].startswith("dist/") and len(f["sha256"]) == 64
        assert f["edits"] and all(e["find"] and e["find"] != e["replace"] and e.get("count", 1) >= 1 and e["why"] for e in f["edits"])
        assert any('__require("fs")' in e["find"] for e in f["edits"])  # the curl fallback crash
    assert cfg["game_mod_jars"]["1.7.10-forge"]["sha256"] and cfg["game_mod_jars"]["1.7.10-forge"]["upstream"]["sha256"]


def test_game_evidence_includes_the_legacy_fml_log(tmp_path):
    # Forge 1.7.10 logs mod loading ("Enabling mod <id>") only in fml-client-latest.log.
    import time as _t
    from runner import task as rtask
    logs = tmp_path / "game" / "logs"
    logs.mkdir(parents=True)
    (logs / "latest.log").write_text("[Client thread/INFO]: Setting user: ModStudio\n")
    (logs / "fml-client-latest.log").write_text("[Client thread/INFO] [gt1710/gt1710]: [gt1710] common setup complete\n")
    ev = tmp_path / "ev"
    ev.mkdir()
    runner = rtask.Runner.__new__(rtask.Runner)
    env = {"crash_dirs": [], "crash_before": [], "log_dirs": [str(logs)], "started": _t.time() - 60}
    crashes, text = runner.collect_game_evidence(env, ev)
    assert "gt1710" in text and (ev / "game-game-fml-client-latest.log").is_file()


SPLASH = """[11:28:46] [Client thread/INFO] [STDOUT/]: [cpw.mods.fml.client.SplashProgress:start:188]: ---- Minecraft Crash Report ----
// I blame Dinnerbone.

Time: 11/4/26 11:28 AM
Description: Loading screen debug info

This is just a prompt for computer specs to be printed. THIS IS NOT A ERROR
"""


def test_legacy_splash_specs_are_not_a_crash_but_real_crashes_are():
    from runner import gametest
    rule = json.loads((ROOT / "config" / "mcp.json").read_text(encoding="utf-8"))["servers"]["minecraft-mod"]
    rule = next(v for v in rule.values() if isinstance(v, dict) and "require_game_log" in json.dumps(v))
    ok_calls = [{"tool": "launch_minecraft", "text": '{"launched": true}', "completed": True, "is_error": False},
                {"tool": "get_minecraft_status", "text": '{"connected": true}', "completed": True, "is_error": False},
                {"tool": "get_screen_buttons", "text": '{"screen": "GuiMainMenu"}', "completed": True, "is_error": False}]
    log = SPLASH + "[Client thread/INFO] [gt1710/gt1710]: [gt1710] common setup complete\n"
    assert gametest._apply_rule(ok_calls, rule, log, "gt1710")["status"] == "passed"
    crash = log + "---- Minecraft Crash Report ----\n// Oops.\n\nDescription: Exception in world tick\n"
    out = gametest._apply_rule(ok_calls, rule, crash, "gt1710")
    assert out["status"] == "failed" and "Crash Report" in out["reason"]
