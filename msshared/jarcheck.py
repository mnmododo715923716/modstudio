"""Structural validation of a built mod JAR (read-only, bounded, never executed)."""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from pathlib import Path

from . import resources
from .safezip import SafeZip, ZipLimitError

MOD_ANNOTATIONS = {
    "forge": b"Lnet/minecraftforge/fml/common/Mod;",
    "neoforge": b"Lnet/neoforged/fml/common/Mod;",
}
LEGACY_MOD_ANNOTATION = b"Lcpw/mods/fml/common/Mod;"  # Forge 1.7.10 (FML in cpw.mods)
MAX_CLASS_SCAN = 4000


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest(sz: SafeZip) -> dict[str, str]:
    if not sz.has("META-INF/MANIFEST.MF"):
        return {}
    out: dict[str, str] = {}
    for line in sz.read("META-INF/MANIFEST.MF", 256 * 1024).decode("utf-8", "replace").splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            out[k.strip()] = v.strip()
    return out


def _check_forge_like(sz: SafeZip, profile: dict, mod_id: str, res: dict) -> None:
    meta_path = profile["metadata"]["path"]
    loader_dep = profile["metadata"]["loader_dep"]
    if not sz.has(meta_path):
        res["errors"].append(f"缺少模组元数据 {meta_path}")
        return
    try:
        toml = tomllib.loads(sz.read(meta_path, 512 * 1024).decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        res["errors"].append(f"{meta_path} 解析失败: {exc}")
        return
    mods = toml.get("mods") or []
    if not mods or not isinstance(mods, list):
        res["errors"].append(f"{meta_path} 没有 [[mods]] 条目")
        return
    bad = [type(m).__name__ for m in mods if not isinstance(m, dict)]
    if bad:  # e.g. mods = ["oops"]: valid TOML, but not a [[mods]] table array
        res["errors"].append(f"{meta_path} 的 mods 必须是 [[mods]] 表数组，发现 {len(bad)} 个非表条目（{', '.join(sorted(set(bad)))}）")
        return
    entry = next((m for m in mods if m.get("modId") == mod_id), None)
    if entry is None:
        res["errors"].append(f"{meta_path} 中没有 modId={mod_id}（实际: {[m.get('modId') for m in mods]}）")
        return
    version = str(entry.get("version", ""))
    if version == "${file.jarVersion}":
        version = _manifest(sz).get("Implementation-Version", version)
    if "${" in version or "${" in json.dumps(toml):
        res["errors"].append(f"{meta_path} 含未展开的占位符")
    dep_table = toml.get("dependencies", {})
    deps = dep_table.get(mod_id, []) if isinstance(dep_table, dict) else None
    if not isinstance(deps, list):
        res["errors"].append(f"{meta_path} 的 dependencies 结构错误：应为 [[dependencies.{mod_id}]] 表数组")
        deps = []
    dep_ids = {d.get("modId") for d in deps if isinstance(d, dict)}
    for need in (loader_dep, "minecraft"):
        if need not in dep_ids:
            res["errors"].append(f"{meta_path} 缺少对 {need} 的依赖声明")
    res["metadata"] = {
        "mod_id": entry.get("modId"),
        "version": version,
        "display_name": entry.get("displayName"),
        "loader": toml.get("modLoader"),
        "loader_version": toml.get("loaderVersion"),
        "dependencies": [
            {"id": d.get("modId"), "range": d.get("versionRange"), "required": d.get("mandatory", d.get("type") == "required")}
            for d in deps if isinstance(d, dict)
        ],
    }
    marker = MOD_ANNOTATIONS[profile["loader"]]
    found = False
    for name in sz.names()[:]:
        if not name.endswith(".class"):
            continue
        data = sz.read(name, 4 * 1024 * 1024)
        if marker in data and mod_id.encode() in data:
            found = True
            res["entry_classes"].append(name[:-6].replace("/", "."))
    if not found:
        res["errors"].append(f"JAR 中找不到带 @Mod(\"{mod_id}\") 注解的类")


def _check_mcmod_info(sz: SafeZip, profile: dict, mod_id: str, res: dict) -> None:
    """Forge 1.7.10: the @Mod annotation (cpw.mods.fml) declares modid/version; mcmod.info is display
    metadata FML matches by modid. Both must agree on the mod id and carry no unexpanded ${...}."""
    meta_path = profile["metadata"]["path"]
    if not sz.has(meta_path):
        res["errors"].append(f"缺少模组元数据 {meta_path}")
        return
    try:
        raw = json.loads(sz.read(meta_path, 512 * 1024).decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        res["errors"].append(f"{meta_path} 解析失败: {exc}")
        return
    mods = raw.get("modList") if isinstance(raw, dict) else raw  # modListVersion 2 object, or the old bare list
    if not isinstance(mods, list) or not mods:
        res["errors"].append(f"{meta_path} 没有模组条目")
        return
    entry = next((m for m in mods if isinstance(m, dict) and m.get("modid") == mod_id), None)
    if entry is None:
        res["errors"].append(f"{meta_path} 中没有 modid={mod_id}（实际: {[m.get('modid') for m in mods if isinstance(m, dict)]}）")
        return
    if "${" in json.dumps(entry):
        res["errors"].append(f"{meta_path} 含未展开的占位符")
    want_mc = profile["minecraft"]
    if entry.get("mcversion") and entry.get("mcversion") != want_mc:
        res["errors"].append(f"{meta_path} 的 mcversion={entry.get('mcversion')}，该项目目标 {want_mc}")
    res["metadata"] = {
        "mod_id": entry.get("modid"),
        "version": str(entry.get("version", "")),
        "display_name": entry.get("name"),
        "loader": "forge",
        "dependencies": [{"id": "forge", "range": profile["loader_version"], "required": True},
                         {"id": "minecraft", "range": f"[{want_mc}]", "required": True}]
                        + [{"id": d, "range": None, "required": True} for d in entry.get("requiredMods") or [] if isinstance(d, str)],
    }
    found = False
    for name in sz.names():
        if not name.endswith(".class"):
            continue
        data = sz.read(name, 4 * 1024 * 1024)
        if LEGACY_MOD_ANNOTATION in data and mod_id.encode() in data:
            found = True
            res["entry_classes"].append(name[:-6].replace("/", "."))
    if not found:
        res["errors"].append(f"JAR 中找不到带 @Mod(modid = \"{mod_id}\") 注解的类（cpw.mods.fml.common.Mod）")


def _check_fabric(sz: SafeZip, profile: dict, mod_id: str, res: dict) -> None:
    if not sz.has("fabric.mod.json"):
        res["errors"].append("缺少 fabric.mod.json")
        return
    try:
        meta = json.loads(sz.read("fabric.mod.json", 512 * 1024).decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        res["errors"].append(f"fabric.mod.json 解析失败: {exc}")
        return
    if not isinstance(meta, dict):
        res["errors"].append(f"fabric.mod.json 顶层必须是对象，实际是 {type(meta).__name__}")
        return
    if meta.get("id") != mod_id:
        res["errors"].append(f"fabric.mod.json id={meta.get('id')!r}，项目要求 {mod_id}")
    version = str(meta.get("version", ""))
    if "${" in version:
        res["errors"].append("fabric.mod.json version 含未展开的占位符")
    depends = meta.get("depends") or {}
    if not isinstance(depends, dict):
        res["errors"].append("fabric.mod.json 的 depends 必须是对象")
        depends = {}
    for need in ("fabricloader", "minecraft"):
        if need not in depends:
            res["errors"].append(f"fabric.mod.json 缺少 depends.{need}")
    entrypoints = meta.get("entrypoints") or {}
    if not isinstance(entrypoints, dict):
        res["errors"].append("fabric.mod.json 的 entrypoints 必须是对象")
        entrypoints = {}
    for kind, eps in entrypoints.items():
        for ep in eps if isinstance(eps, list) else []:
            target = ep if isinstance(ep, str) else (ep.get("value") if isinstance(ep, dict) else None)
            if not isinstance(target, str):
                continue
            cls = target.split("::")[0]
            if not sz.has(cls.replace(".", "/") + ".class"):
                res["errors"].append(f"entrypoint {kind} 指向的类 {cls} 不在 JAR 中")
            else:
                res["entry_classes"].append(cls)
    for mixin in (meta.get("mixins") if isinstance(meta.get("mixins"), list) else []):
        cfg = mixin if isinstance(mixin, str) else mixin.get("config") if isinstance(mixin, dict) else None
        if cfg and not sz.has(cfg):
            res["errors"].append(f"mixin 配置 {cfg} 不在 JAR 中")
    res["metadata"] = {
        "mod_id": meta.get("id"),
        "version": version,
        "display_name": meta.get("name"),
        "loader": "fabric",
        "dependencies": [{"id": k, "range": v, "required": True} for k, v in depends.items()],
    }
    # A Fabric runtime jar must be remapped to intermediary: references to Mojang-named
    # net/minecraft/<pkg>/ classes mean the named dev jar was picked.
    named = re.compile(rb"net/minecraft/(world|client|server|core|network|util|resources|nbt|commands|data|tags|sounds|stats|gametest|advancements|locale)/(?:[a-z0-9_]+/)*[A-Z]")
    scanned = 0
    for name in sz.names():
        if name.endswith(".class") and scanned < MAX_CLASS_SCAN:
            scanned += 1
            if named.search(sz.read(name, 4 * 1024 * 1024)):
                res["errors"].append(f"{name} 引用了 Mojang 命名的 Minecraft 类：这是未 remap 的开发态 JAR")
                break


def inspect_jar(path: str | Path, profile: dict, mod_id: str, expected_version: str | None = None) -> dict:
    """Returns {"ok", "errors", "warnings", "metadata", "sha256", "size", "stats", "resources"}."""
    path = Path(path)
    res: dict = {"ok": False, "errors": [], "warnings": [], "metadata": {}, "entry_classes": [], "stats": {}}
    try:
        res["size"] = path.stat().st_size
        res["sha256"] = sha256_file(path)
        with SafeZip(path) as sz:
            bad = sz.test()
            if bad:
                res["errors"].append(f"CRC 校验失败: {bad}")
            names = sz.names()
            classes = [n for n in names if n.endswith(".class")]
            res["stats"] = {
                "entries": len(names),
                "classes": len(classes),
                "assets": sum(1 for n in names if n.startswith(f"assets/{mod_id}/") and not n.endswith("/")),
                "data": sum(1 for n in names if n.startswith(f"data/{mod_id}/") and not n.endswith("/")),
            }
            if not classes:
                res["errors"].append("JAR 中没有任何 .class 文件")
            target = profile.get("java", {}).get("game")
            majors = set()
            for name in classes[:MAX_CLASS_SCAN]:
                head = sz.read(name, 4 * 1024 * 1024)[:8]
                if len(head) == 8 and head[:4] == b"\xca\xfe\xba\xbe":
                    majors.add(int.from_bytes(head[6:8], "big"))
            if majors:
                res["stats"]["class_major_max"] = max(majors)
                if isinstance(target, int) and max(majors) > target + 44:
                    res["errors"].append(f"类文件字节码版本 {max(majors)}（Java {max(majors) - 44}）高于游戏运行 Java {target}")
            if not sz.has("META-INF/MANIFEST.MF"):
                res["warnings"].append("缺少 META-INF/MANIFEST.MF")
            fmt = profile["metadata"]["format"]
            if fmt == "forge_mods_toml":
                _check_forge_like(sz, profile, mod_id, res)
            elif fmt == "fabric_mod_json":
                _check_fabric(sz, profile, mod_id, res)
            elif fmt == "forge_mcmod_info":
                _check_mcmod_info(sz, profile, mod_id, res)
            else:
                res["errors"].append(f"未知元数据格式 {fmt}")
            if expected_version and res["metadata"].get("version") and res["metadata"]["version"] != expected_version:
                res["errors"].append(f"元数据版本 {res['metadata']['version']} 与项目设定 {expected_version} 不一致")
            declared = [d["id"] for d in res["metadata"].get("dependencies", []) if d.get("id")]
            rep = resources.validate(resources.entries_from_zip(sz), mod_id=mod_id, profile=profile, declared_namespaces=declared)
            res["resources"] = rep.as_dict()
            if not rep.ok:
                res["errors"].append(f"资源校验失败：{rep.as_dict()['errors']} 个错误")
    except ZipLimitError as exc:
        res["errors"].append(f"JAR 读取被拒绝: {exc}")
    except OSError as exc:
        res["errors"].append(f"JAR 读取失败: {exc}")
    except Exception as exc:  # unexpected metadata shape: a validation failure, never a crash / HTTP 500, never a pass
        res["errors"].append(f"JAR 元数据结构异常，无法完成校验：{type(exc).__name__}: {exc}")
    res["ok"] = not res["errors"]
    return res
