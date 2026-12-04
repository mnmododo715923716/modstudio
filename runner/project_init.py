"""Project initialization adapters: Forge (1.20.1 MDK, 1.7.10 GTNH template), NeoForge and Fabric.

Each adapter starts from the profile's pinned template archive (SHA-256 verified),
extracts it safely, applies the profile's version pins, removes the template's
example sources and writes loader-specific skeleton code + metadata. Templates keep
their complete Gradle Wrapper (verified present).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from msshared.ids import class_name_for, validate_mod_id, validate_package, validate_version
from msshared.jarcheck import sha256_file
from msshared.safezip import SafeZip, ZipLimits

TEMPLATES = Path("/opt/modstudio/templates")
SKELETONS = Path("/opt/modstudio/profiles/skeleton")
WRAPPER_FILES = ("gradlew", "gradlew.bat", "gradle/wrapper/gradle-wrapper.jar", "gradle/wrapper/gradle-wrapper.properties")
GITIGNORE = """# Mod Studio managed
build/
.gradle/
out/
run/
runs/
logs/
bin/
.idea/
*.iml
.vscode/
.modstudio/
*.log
crash-reports/
.env
"""


class InitError(RuntimeError):
    pass


def set_properties(path: Path, values: dict[str, str]) -> None:
    """Update key=value lines in a .properties file, appending missing keys."""
    lines = path.read_text(encoding="utf-8").splitlines()
    seen = set()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*=", line)
        if m and m.group(1) in values:
            key = m.group(1)
            lines[i] = f"{key}={values[key]}"
            seen.add(key)
    for k, v in values.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_properties(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*=(.*)$", line)
        if m and not line.lstrip().startswith("#"):
            out[m.group(1)] = m.group(2).strip()
    return out


def _prop_escape(v: str) -> str:
    """Escape for java.util.Properties: Gradle reads gradle.properties as ISO-8859-1, so every
    non-ASCII character (e.g. a Chinese mod name) must be written as \\uXXXX (UTF-16 units)."""
    out = []
    for ch in v.replace("\\", "\\\\").replace("\n", "\\n"):
        if ord(ch) < 0x80:
            out.append(ch)
        else:
            units = ch.encode("utf-16-be")
            out.extend("\\u%04x" % int.from_bytes(units[i:i + 2], "big") for i in range(0, len(units), 2))
    return "".join(out)


def _render(template: str, ctx: dict[str, str]) -> str:
    for k, v in ctx.items():
        template = template.replace(f"@@{k}@@", v)
    if "@@" in template:
        raise InitError("unrendered skeleton placeholder")
    return template


class BaseAdapter:
    loader = ""

    def __init__(self, profile: dict, spec: dict):
        self.profile = profile
        self.mod_id = validate_mod_id(spec["mod_id"])
        self.package = validate_package(spec["package"])
        self.version = validate_version(spec.get("version") or "0.1.0")
        self.name = (spec.get("name") or self.mod_id).replace("\n", " ")[:80]
        self.description = (spec.get("description") or "").replace("\n", " ")[:300]
        self.authors = (spec.get("authors") or "Mod Studio").replace("\n", " ")[:120]
        self.cls = class_name_for(self.mod_id)
        self.ctx = {"PACKAGE": self.package, "CLASS": self.cls, "MODID": self.mod_id}

    # -- shared steps -------------------------------------------------------------
    def extract_template(self, dest: Path) -> dict:
        tpl = self.profile["template"]
        archive = TEMPLATES / tpl["file"]
        if not archive.is_file():
            raise InitError(f"template archive missing in image: {tpl['file']}")
        digest = sha256_file(archive)
        if digest != tpl["sha256"]:
            raise InitError(f"template SHA-256 mismatch: {digest}")
        with SafeZip(archive, ZipLimits(max_archive_bytes=64 << 20, max_total_uncompressed=256 << 20)) as sz:
            sz.extract_all(dest, strip_prefix=tpl.get("strip_prefix", ""))
        missing = [f for f in WRAPPER_FILES if not (dest / f).is_file()]
        if missing:
            raise InitError(f"template lacks Gradle Wrapper files: {missing}")
        (dest / "gradlew").chmod(0o755)
        raw = (dest / "gradlew").read_bytes()
        if b"\r\n" in raw:
            (dest / "gradlew").write_bytes(raw.replace(b"\r\n", b"\n"))
        wrapper = read_properties(dest / "gradle/wrapper/gradle-wrapper.properties")
        want = self.profile["gradle"]["wrapper_version"]
        if f"gradle-{want}-" not in wrapper.get("distributionUrl", ""):
            raise InitError(f"wrapper version mismatch: {wrapper.get('distributionUrl')} (profile {want})")
        for rel in tpl.get("remove", []):
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents:
                raise InitError(f"refusing to remove outside project: {rel}")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        for pin in tpl.get("pins", []):
            f = dest / pin["file"]
            text = f.read_text(encoding="utf-8")
            if pin["find"] not in text:
                raise InitError(f"pin target not found in {pin['file']}: {pin['find']}")
            f.write_text(text.replace(pin["find"], pin["replace"]), encoding="utf-8")
        return {"template": tpl["source"], "sha256": digest, "wrapper": wrapper.get("distributionUrl")}

    def java_dir(self, dest: Path, source_set: str = "main") -> Path:
        d = dest / "src" / source_set / "java" / Path(*self.package.split("."))
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_lang(self, dest: Path, root: str = "src/main/resources") -> None:
        lang = dest / root / "assets" / self.mod_id / "lang"
        lang.mkdir(parents=True, exist_ok=True)
        for code in ("en_us", "zh_cn"):
            p = lang / f"{code}.json"
            if not p.exists():
                p.write_text("{}\n", encoding="utf-8")

    def apply(self, dest: Path) -> None:
        raise NotImplementedError


class ForgeAdapter(BaseAdapter):
    """Forge 1.20.1 MDK: gradle.properties drive mods.toml expansion; @Mod entry class."""
    loader = "forge"

    def apply(self, dest: Path) -> None:
        props = self.profile["properties"]
        set_properties(dest / props["file"], {
            props["mod_id"]: self.mod_id, props["mod_name"]: _prop_escape(self.name),
            props["group"]: self.package, props["version"]: self.version,
            props["authors"]: _prop_escape(self.authors), props["license"]: "All Rights Reserved",
            props["description"]: _prop_escape(self.description or self.name),
        })
        toml = (dest / "src/main/resources/META-INF/mods.toml").read_text(encoding="utf-8")
        if "${mod_id}" not in toml:
            raise InitError("Forge mods.toml is not the expected gradle-expanded template")
        skel = (SKELETONS / self.profile["skeleton"] / "Main.java").read_text(encoding="utf-8")
        (self.java_dir(dest) / f"{self.cls}.java").write_text(_render(skel, self.ctx), encoding="utf-8")
        self.write_lang(dest)


class NeoForgeAdapter(BaseAdapter):
    """NeoForge 1.21.1 ModDevGradle MDK: neoforge.mods.toml under src/main/templates."""
    loader = "neoforge"

    def apply(self, dest: Path) -> None:
        props = self.profile["properties"]
        set_properties(dest / props["file"], {
            props["mod_id"]: self.mod_id, props["mod_name"]: _prop_escape(self.name),
            props["group"]: self.package, props["version"]: self.version, props["license"]: "All Rights Reserved",
        })
        tpl = dest / "src/main/templates/META-INF/neoforge.mods.toml"
        text = tpl.read_text(encoding="utf-8")
        if "${mod_id}" not in text:
            raise InitError("neoforge.mods.toml is not the expected template")
        desc = (self.description or self.name).replace("'''", "")
        text = re.sub(r"description='''.*?'''", f"description='''{desc}'''", text, flags=re.S)
        text = re.sub(r'(?m)^#?authors=.*$', f'authors="{self.authors.replace(chr(34), "")}"', text, count=1)
        tpl.write_text(text, encoding="utf-8")
        skel = (SKELETONS / self.profile["skeleton"] / "Main.java").read_text(encoding="utf-8")
        (self.java_dir(dest) / f"{self.cls}.java").write_text(_render(skel, self.ctx), encoding="utf-8")
        self.write_lang(dest)


class FabricAdapter(BaseAdapter):
    """Fabric example mod (split client source set): fabric.mod.json is generated."""
    loader = "fabric"

    def apply(self, dest: Path) -> None:
        props = self.profile["properties"]
        set_properties(dest / props["file"], {props["group"]: self.package, props["version"]: self.version})
        settings = dest / "settings.gradle"
        s = settings.read_text(encoding="utf-8")
        s, n = re.subn(r"rootProject\.name\s*=\s*'[^']*'", f"rootProject.name = '{self.mod_id}'", s)
        if n != 1:
            raise InitError("settings.gradle rootProject.name not found")
        settings.write_text(s, encoding="utf-8")
        build = dest / "build.gradle"
        b = build.read_text(encoding="utf-8")
        b, n = re.subn(r'mods\s*\{\s*"modid"\s*\{', f'mods {{\n\t\t"{self.mod_id}" {{', b)
        if n != 1:
            raise InitError("build.gradle loom mods block not found")
        build.write_text(b, encoding="utf-8")
        skel_dir = SKELETONS / self.profile["skeleton"]
        (self.java_dir(dest) / f"{self.cls}.java").write_text(_render((skel_dir / "Main.java").read_text(encoding="utf-8"), self.ctx), encoding="utf-8")
        client_dir = self.java_dir(dest, "client") / "client"
        client_dir.mkdir(parents=True, exist_ok=True)
        (client_dir / f"{self.cls}Client.java").write_text(_render((skel_dir / "Client.java").read_text(encoding="utf-8"), self.ctx), encoding="utf-8")
        res = dest / "src/main/resources"
        old_icon = res / "assets/modid/icon.png"
        new_assets = res / "assets" / self.mod_id
        new_assets.mkdir(parents=True, exist_ok=True)
        if old_icon.exists():
            shutil.move(str(old_icon), str(new_assets / "icon.png"))
            shutil.rmtree(res / "assets/modid", ignore_errors=True)
        game = next(d for d in self.profile["dependencies"] if d["id"] == "minecraft")
        loader = next(d for d in self.profile["dependencies"] if d["id"] == "fabricloader")
        meta = {
            "schemaVersion": 1,
            "id": self.mod_id,
            "version": "${version}",
            "name": self.name,
            "description": self.description,
            "authors": [a.strip() for a in self.authors.split(",") if a.strip()],
            "license": "All-Rights-Reserved",
            "icon": f"assets/{self.mod_id}/icon.png",
            "environment": "*",
            "entrypoints": {
                "main": [f"{self.package}.{self.cls}"],
                "client": [f"{self.package}.client.{self.cls}Client"],
            },
            "depends": {
                "fabricloader": loader["range"],
                "minecraft": game["range"],
                "java": f">={self.profile['java']['game']}",
                "fabric-api": "*",
            },
        }
        (res / "fabric.mod.json").write_text(json.dumps(meta, ensure_ascii=False, indent="\t") + "\n", encoding="utf-8")
        self.write_lang(dest)


def _java_string(v: str) -> str:
    """Body of a Java string literal: escape quotes/backslashes, non-ASCII as \\uXXXX (any source encoding)."""
    out = []
    for ch in v.replace("\\", "\\\\").replace('"', '\\"'):
        if ord(ch) < 0x20:  # javac expands \u000a before lexing: a newline would end the literal
            continue
        if ord(ch) < 0x80:
            out.append(ch)
        else:
            units = ch.encode("utf-16-be")
            out.extend("\\u%04x" % int.from_bytes(units[i:i + 2], "big") for i in range(0, len(units), 2))
    return "".join(out)


class LegacyForgeAdapter(BaseAdapter):
    """Forge 1.7.10 on the GTNH ExampleMod1.7.10 template (RetroFuturaGradle): gradle.properties drive the
    mod id/group and the generated Tags class; mcmod.info is expanded from ${modId}/${modVersion}; the
    @Mod annotation is the entry point. Language files are legacy key=value .lang files."""
    loader = "forge"

    def apply(self, dest: Path) -> None:
        props = self.profile["properties"]
        set_properties(dest / props["file"], {
            props["mod_id"]: self.mod_id, props["mod_name"]: _prop_escape(self.name), props["group"]: self.package,
            props["tags_class"]: f"{self.package}.Tags", props["version"]: self.version, **props.get("fixed", {}),
        })
        info = dest / "src/main/resources/mcmod.info"
        text = info.read_text(encoding="utf-8")
        if "${modId}" not in text or "${modVersion}" not in text:
            raise InitError("mcmod.info is not the expected gradle-expanded template")
        data = json.loads(text)
        entry = data["modList"][0]
        entry.update({"description": self.description or self.name, "url": "", "updateUrl": "",
                      "authorList": [a.strip() for a in self.authors.split(",") if a.strip()], "credits": ""})
        info.write_text(json.dumps(data, ensure_ascii=False, indent="\t") + "\n", encoding="utf-8")
        ctx = {**self.ctx, "NAME": _java_string(self.name)}
        skel = SKELETONS / self.profile["skeleton"]
        java = self.java_dir(dest)
        (java / f"{self.cls}.java").write_text(_render((skel / "Main.java").read_text(encoding="utf-8"), ctx), encoding="utf-8")
        for name in ("CommonProxy", "ClientProxy"):
            (java / f"{name}.java").write_text(_render((skel / f"{name}.java").read_text(encoding="utf-8"), ctx), encoding="utf-8")
        lang = dest / "src/main/resources/assets" / self.mod_id / "lang"
        lang.mkdir(parents=True, exist_ok=True)
        for code in ("en_US", "zh_CN"):  # 1.7.10 reads assets/<modid>/lang/<ll_CC>.lang (key=value, UTF-8)
            p = lang / f"{code}.lang"
            if not p.exists():
                p.write_text("", encoding="utf-8")


ADAPTERS = {"forge": ForgeAdapter, "neoforge": NeoForgeAdapter, "fabric": FabricAdapter}
LEGACY_ADAPTERS = {"forge_mcmod_info": LegacyForgeAdapter}


def adapter_for(profile: dict, spec: dict) -> BaseAdapter:
    cls = LEGACY_ADAPTERS.get(profile["metadata"]["format"]) or ADAPTERS[profile["loader"]]
    return cls(profile, spec)


def git(workspace: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {"GIT_AUTHOR_NAME": "Mod Studio", "GIT_AUTHOR_EMAIL": "agent@modstudio.local",
           "GIT_COMMITTER_NAME": "Mod Studio", "GIT_COMMITTER_EMAIL": "agent@modstudio.local",
           "HOME": "/home/agent", "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", "-c", "safe.directory=*", "-c", "core.autocrlf=false", *args], cwd=workspace,
                          capture_output=True, text=True, check=check, env=env)


def init_project(workspace: Path, profile: dict, spec: dict, requirements: str) -> dict:
    """Initialize an empty /workspace. Refuses to touch an initialized project."""
    if (workspace / ".modstudio" / "project.json").exists() or (workspace / ".git").exists():
        raise InitError("工作区已初始化，拒绝覆盖已有项目")
    leftovers = [p.name for p in workspace.iterdir() if p.name not in (".modstudio",)] if workspace.exists() else []
    if leftovers:
        raise InitError(f"工作区不为空，拒绝初始化: {leftovers[:5]}")
    adapter = adapter_for(profile, spec)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        stage = Path(tmp) / "p"
        info = adapter.extract_template(stage)
        adapter.apply(stage)
        for item in stage.iterdir():
            shutil.move(str(item), str(workspace / item.name))
    gi = workspace / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    gi.write_text(existing.rstrip() + "\n\n" + GITIGNORE, encoding="utf-8")
    docs = workspace / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "REQUIREMENTS.md").write_text(f"# 需求说明\n\n## 初始需求\n\n{requirements.strip()}\n", encoding="utf-8")
    (docs / "STATUS.md").write_text(
        "# 当前实现状态\n\n（由 Agent 每轮更新：已实现功能、已知问题、下一步。）\n\n## 已实现\n\n- 项目骨架\n\n## 已知问题\n\n- 无\n",
        encoding="utf-8")
    (workspace / "CLAUDE.md").write_text(
        f"# {adapter.name} ({adapter.mod_id})\n\n"
        "@.modstudio/PLATFORM.md\n\n"
        "## 项目约定\n\n"
        f"- Mod ID: `{adapter.mod_id}`，包名: `{adapter.package}`，主类: `{adapter.cls}`\n"
        f"- 目标: Minecraft {profile['minecraft']} / {profile['loader']} {profile['loader_version']}\n"
        "- 需求见 docs/REQUIREMENTS.md；实现状态与已知问题见 docs/STATUS.md（每轮结束前更新）。\n",
        encoding="utf-8")
    meta = {"mod_id": adapter.mod_id, "package": adapter.package, "main_class": adapter.cls, "profile_id": profile["id"],
            "minecraft": profile["minecraft"], "loader": profile["loader"], "loader_version": profile["loader_version"],
            "template": info}
    (workspace / ".modstudio").mkdir(exist_ok=True)
    (workspace / ".modstudio" / "project.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    git(workspace, "init", "-q", "-b", "main")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-q", "-m", f"Initialize {adapter.mod_id} from {profile['id']} template\n\nTemplate: {info['template']}\nSHA-256: {info['sha256']}")
    meta["commit"] = git(workspace, "rev-parse", "HEAD").stdout.strip()
    return meta
