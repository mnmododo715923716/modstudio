import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from msshared.profiles import load_profiles

ROOT = Path(__file__).resolve().parent.parent
PROFILES = load_profiles(ROOT / "profiles")
CACHE = ROOT / "templates" / "cache"


@pytest.fixture(scope="session")
def templates():
    """Pinned template archives (downloaded once, SHA-256 verified by the fetch script)."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    cp = subprocess.run([sys.executable, str(ROOT / "scripts" / "fetch_templates.py"), "--dest", str(CACHE)], capture_output=True, text=True)
    if cp.returncode != 0:
        pytest.skip(f"templates unavailable (offline?): {cp.stderr[-300:]}")
    return CACHE


@pytest.fixture()
def adapters(templates, monkeypatch):
    from runner import project_init
    monkeypatch.setattr(project_init, "TEMPLATES", templates)
    monkeypatch.setattr(project_init, "SKELETONS", ROOT / "profiles" / "skeleton")
    original = project_init.tempfile.TemporaryDirectory
    monkeypatch.setattr(project_init.tempfile, "TemporaryDirectory", lambda dir=None: original())  # /tmp may not exist on Windows
    return project_init


SPEC = {"mod_id": "orepro", "package": "com.example.orepro", "name": "Ore Pro", "version": "0.2.0", "description": "machines", "authors": "alice"}


@pytest.mark.parametrize("pid", ["forge-1.20.1", "neoforge-1.21.1", "fabric-1.20.1", "fabric-1.21.1", "forge-1.7.10"])
def test_loader_adapters_produce_distinct_complete_projects(adapters, tmp_path, pid):
    ws = tmp_path / "ws"
    ws.mkdir()
    meta = adapters.init_project(ws, PROFILES[pid], SPEC, "需求")
    for f in ("gradlew", "gradlew.bat", "gradle/wrapper/gradle-wrapper.jar", "gradle/wrapper/gradle-wrapper.properties", "CLAUDE.md",
              "docs/REQUIREMENTS.md", "docs/STATUS.md", ".modstudio/project.json"):
        assert (ws / f).is_file(), f
    assert "@.modstudio/PLATFORM.md" in (ws / "CLAUDE.md").read_text(encoding="utf-8")
    props = adapters.read_properties(ws / "gradle.properties")
    loader = PROFILES[pid]["loader"]
    main = ws / "src/main/java/com/example/orepro/OreproMod.java"
    assert main.is_file() and "package com.example.orepro;" in main.read_text()
    assert not (ws / "src/main/java/com/example/examplemod").exists() and not (ws / "src/main/java/com/example/ExampleMod.java").exists()
    if pid == "forge-1.7.10":
        assert props["modId"] == "orepro" and props["modGroup"] == "com.example.orepro" and props["modVersion"] == "0.2.0"
        assert props["generateGradleTokenClass"] == "com.example.orepro.Tags" and props["gtnh.modules.gitVersion"] == "false"
        assert props["disableSpotless"] == "true" and props["disableCheckstyle"] == "true"
        text = main.read_text()
        assert "cpw.mods.fml.common.Mod" in text and 'NAME = "Ore Pro"' in text and "version = Tags.VERSION" in text
        assert (ws / "src/main/java/com/example/orepro/ClientProxy.java").is_file() and not (ws / "src/main/java/com/myname").exists()
        info = json.loads((ws / "src/main/resources/mcmod.info").read_text(encoding="utf-8"))["modList"][0]
        assert info["modid"] == "${modId}" and info["version"] == "${modVersion}" and info["authorList"] == ["alice"] and info["url"] == ""
        assert (ws / "src/main/resources/assets/orepro/lang/en_US.lang").is_file() and not (ws / ".github").exists()
    elif loader == "forge":
        assert props["mod_id"] == "orepro" and props["mod_version"] == "0.2.0" and props["mod_group_id"] == "com.example.orepro"
        assert "version '6.0.54'" in (ws / "build.gradle").read_text() and "[6.0,6.2)" not in (ws / "build.gradle").read_text()
        assert "net.minecraftforge.fml.common.Mod" in main.read_text()
    elif loader == "neoforge":
        assert props["mod_id"] == "orepro" and "net.neoforged.fml.common.Mod" in main.read_text()
        assert "${mod_id}" in (ws / "src/main/templates/META-INF/neoforge.mods.toml").read_text()
    else:
        fmj = json.loads((ws / "src/main/resources/fabric.mod.json").read_text(encoding="utf-8"))
        assert fmj["id"] == "orepro" and fmj["entrypoints"]["main"] == ["com.example.orepro.OreproMod"] and "mixins" not in fmj
        assert props["loom_version"] == "1.19.3" and "SNAPSHOT" not in (ws / "gradle.properties").read_text()
        assert "rootProject.name = 'orepro'" in (ws / "settings.gradle").read_text()
        assert (ws / "src/client/java/com/example/orepro/client/OreproModClient.java").is_file()
    log = subprocess.run(["git", "-c", "safe.directory=*", "log", "--oneline"], cwd=ws, capture_output=True, text=True).stdout
    assert "Initialize orepro" in log and meta["commit"]
    with pytest.raises(adapters.InitError):
        adapters.init_project(ws, PROFILES[pid], SPEC, "again")  # never re-initialise / overwrite


@pytest.mark.parametrize("pid", ["forge-1.20.1", "neoforge-1.21.1", "forge-1.7.10"])
def test_non_ascii_names_survive_gradle_properties(adapters, tmp_path, pid):
    ws = tmp_path / "ws"
    ws.mkdir()
    adapters.init_project(ws, PROFILES[pid], {**SPEC, "name": "矿石加工机 🔧", "description": "自动加工\n矿石"}, "x")
    raw = (ws / "gradle.properties").read_bytes()
    assert raw.isascii(), "Gradle reads gradle.properties as ISO-8859-1"
    props = adapters.read_properties(ws / "gradle.properties")
    name_key = PROFILES[pid]["properties"]["mod_name"]
    if pid == "forge-1.7.10":  # the name is also a Java string constant in the @Mod class
        java = (ws / "src/main/java/com/example/orepro/OreproMod.java").read_bytes()
        assert java.isascii() and b'NAME = "\\u77ff\\u77f3' in java
    # java.util.Properties semantics: \uXXXX escapes (surrogate pairs for non-BMP characters)
    decoded = props[name_key].encode("ascii").decode("unicode_escape").encode("utf-16", "surrogatepass").decode("utf-16")
    assert decoded == "矿石加工机 🔧"


def test_adapter_rejects_bad_identifiers(adapters, tmp_path):
    for bad in ({**SPEC, "mod_id": "Ore-Pro"}, {**SPEC, "package": "com.example.class"}, {**SPEC, "mod_id": "minecraft"}):
        with pytest.raises(ValueError):
            adapters.init_project(tmp_path, PROFILES["forge-1.20.1"], bad, "x")


def test_template_hash_mismatch_is_fatal(adapters, tmp_path, monkeypatch):
    prof = json.loads(json.dumps(PROFILES["forge-1.20.1"]))
    prof["template"]["sha256"] = "0" * 64
    with pytest.raises(adapters.InitError):
        adapters.init_project(tmp_path, prof, SPEC, "x")


def test_supervisor_dotenv_and_mount_boundaries(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "supervisor"))
    import runner_supervisor as rs
    env = tmp_path / ".env"
    env.write_text("# comment\nMODSTUDIO_SUPERVISOR_TOKEN='" + "t" * 40 + "'\nMODSTUDIO_HOST_DATA_DIR=" + str(tmp_path / "data") +
                   "\nANTHROPIC_AUTH_TOKEN=secret-token-value\nbad line\nlower=ignored\n", encoding="utf-8")
    d = rs.read_dotenv(env)
    assert d["MODSTUDIO_SUPERVISOR_TOKEN"] == "t" * 40 and "lower" not in d
    cfg = rs.Config(env)
    sup = rs.Supervisor.__new__(rs.Supervisor)
    sup.cfg = cfg
    pid, tid = "a" * 32, "b" * 32
    mounts = sup.mounts(pid, tid)
    hosts = [m.rsplit(":", 2)[0] for m in mounts]
    targets = [m.rsplit(":", 2)[1] for m in mounts]
    assert targets == ["/workspace", "/state/claude", "/home/agent", "/cache/gradle", "/cache/mcp", "/task/in", "/task/out"]
    for h in hosts:
        assert (pid in h) or (tid in h), h  # only this project's / this task's directories
    assert not any(h.rstrip("/\\").endswith("projects") or h.rstrip("/\\") == str(cfg.data_dir) for h in hosts)
    assert mounts[5].endswith(":ro")
    from modstudio.config import task_container_env
    out, _ = task_container_env(cfg.env)
    assert "MODSTUDIO_SUPERVISOR_TOKEN" not in out and out["ANTHROPIC_AUTH_TOKEN"] == "secret-token-value"


def test_supervisor_cache_volumes_are_per_project(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "supervisor"))
    import runner_supervisor as rs
    env = tmp_path / ".env"
    env.write_text(f"MODSTUDIO_SUPERVISOR_TOKEN={'t' * 40}\nMODSTUDIO_HOST_DATA_DIR={tmp_path / 'data'}\nMODSTUDIO_CACHE_VOLUMES=1\n",
                   encoding="utf-8")
    calls = []

    def fake_docker(*args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if args[:2] == ("volume", "inspect") else 0, "", "")
    monkeypatch.setattr(rs, "docker", fake_docker)
    sup = rs.Supervisor.__new__(rs.Supervisor)
    sup.cfg = rs.Config(env)
    pid, tid = "c" * 32, "d" * 32
    mounts = sup.mounts(pid, tid)
    assert f"ms-gradle-{pid}:/cache/gradle:rw" in mounts and f"ms-mcp-{pid}:/cache/mcp:rw" in mounts
    assert ("volume", "create", "--label", f"modstudio.project={pid}", f"ms-gradle-{pid}") in calls
    assert not (tmp_path / "data" / "projects" / pid / "gradle").exists()
