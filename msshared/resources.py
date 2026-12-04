"""Version-aware Minecraft resource/data validation over a source tree or a JAR.

Distinguishes the project's own namespace, vanilla ('minecraft') and declared
dependency namespaces: only own-namespace references must resolve inside the
project; vanilla references are reported as unchecked info, declared
dependencies are external, anything else is a warning.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .ids import RESOURCE_NAME_RE, RESOURCE_PATH_RE
from .pngmeta import read_png_info

# Data folders renamed from plural to singular in 1.21 (data pack format 45+).
PLURAL_TO_SINGULAR = {
    "recipes": "recipe", "loot_tables": "loot_table", "advancements": "advancement",
    "structures": "structure", "predicates": "predicate", "item_modifiers": "item_modifier",
    "functions": "function",
}
TAG_PLURAL_TO_SINGULAR = {"blocks": "block", "items": "item", "entity_types": "entity_type", "fluids": "fluid", "game_events": "game_event", "functions": "function"}
KNOWN_VANILLA_MODEL_PARENTS = {
    "block/block", "block/cube", "block/cube_all", "block/cube_column", "block/cube_column_horizontal",
    "block/cube_bottom_top", "block/orientable", "block/orientable_with_bottom", "block/orientable_vertical",
    "block/cube_top", "block/slab", "block/slab_top", "block/stairs", "block/inner_stairs", "block/outer_stairs",
    "block/leaves", "block/cross", "block/tinted_cross", "block/carpet", "block/fence_post", "block/button",
    "block/pressure_plate_up", "block/template_glass_pane_post", "block/thin_block",
    "item/generated", "item/handheld", "item/handheld_rod", "builtin/generated", "builtin/entity",
}
LEGACY_LANG_RE = re.compile(r"^[a-z]{2,3}_[A-Z]{2}\.lang$")  # 1.7.10: en_US.lang, zh_CN.lang
MAX_TEXTURE_EDGE = 1024
MAX_JSON_BYTES = 2 * 1024 * 1024


@dataclass
class Finding:
    level: str  # error | warning | info
    path: str
    msg: str

    def as_dict(self) -> dict:
        return {"level": self.level, "path": self.path, "msg": self.msg}


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    def add(self, level: str, path: str, msg: str) -> None:
        self.findings.append(Finding(level, path, msg))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "errors": sum(1 for f in self.findings if f.level == "error"),
            "warnings": sum(1 for f in self.findings if f.level == "warning"),
            "stats": self.stats,
            "findings": [f.as_dict() for f in self.findings[:500]],
        }


Reader = Callable[[], bytes]


def _symlink_reader() -> bytes:
    raise ValueError("不允许符号链接资源")


def entries_from_dirs(roots: Iterable[Path]) -> dict[str, Reader]:
    """Collect assets/ data/ pack.mcmeta from resource roots (later roots don't override earlier)."""
    out: dict[str, Reader] = {}
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.is_symlink():
                out.setdefault(p.relative_to(root).as_posix(), _symlink_reader)
                continue
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if rel.startswith(("assets/", "data/")) or rel == "pack.mcmeta":
                out.setdefault(rel, (lambda p=p: p.read_bytes()))
    return out


def entries_from_zip(sz) -> dict[str, Reader]:
    out: dict[str, Reader] = {}
    for name in sz.names():
        if name.endswith("/"):
            continue
        if name.startswith(("assets/", "data/")) or name == "pack.mcmeta":
            out[name] = (lambda n=name: sz.read(n, MAX_JSON_BYTES * 8))
    return out


def _split_ref(ref: str, default_ns: str = "minecraft") -> tuple[str, str]:
    if ":" in ref:
        ns, path = ref.split(":", 1)
    else:
        ns, path = default_ns, ref
    return ns, path


def _load_json(report: Report, path: str, reader: Reader):
    try:
        data = reader()
        if len(data) > MAX_JSON_BYTES:
            report.add("error", path, "JSON 文件过大")
            return None
        return json.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        report.add("error", path, "JSON 不是 UTF-8 编码")
    except json.JSONDecodeError as exc:
        report.add("error", path, f"JSON 解析失败: {exc.msg} (行 {exc.lineno})")
    except ValueError as exc:
        report.add("error", path, str(exc))
    return None


def validate(entries: dict[str, Reader], *, mod_id: str, profile: dict, declared_namespaces: Iterable[str] = ()) -> Report:
    report = Report()
    style = profile.get("resources", {}).get("data_dir_style", "plural")
    expected_pack = profile.get("resources", {}).get("pack_format")
    external = set(declared_namespaces) | {"c", "forge", "neoforge", "fabric"}
    textures: dict[str, dict] = {}
    models: set[str] = set()
    counts = {"textures": 0, "models": 0, "blockstates": 0, "lang": 0, "mcmeta": 0, "data": 0}
    # Minecraft 1.7.10: no JSON models/blockstates or data packs (textures are bound in code), legacy
    # key=value .lang files named ll_CC.lang, textures under textures/blocks and textures/items.
    legacy = profile.get("resources", {}).get("style") == "legacy"

    names = set(entries)
    for path in sorted(names):
        parts = path.split("/")
        legacy_lang = legacy and len(parts) == 4 and parts[0] == "assets" and parts[2] == "lang" and path.endswith(".lang")
        if parts[0] in ("assets", "data") and len(parts) >= 3:
            ns = parts[1]
            if not RESOURCE_NAME_RE.match(ns):
                report.add("error", path, f"命名空间 '{ns}' 含非法字符（只允许小写字母、数字、_ . -）")
            rel = "/".join(parts[2:])
            if legacy_lang:
                pass  # checked below: ll_CC.lang keeps its upper-case country code
            elif not RESOURCE_PATH_RE.match(rel):
                report.add("error", path, "资源路径必须为小写字母、数字、_ . - /（Minecraft 会拒绝大写）")
            if parts[0] == "assets" and ns != mod_id and ns != "minecraft" and ns not in external:
                report.add("warning", path, f"assets 使用了非本项目命名空间 '{ns}'")
        if legacy_lang:
            counts["lang"] += 1
            if not LEGACY_LANG_RE.match(parts[3]):
                report.add("error", path, f"1.7.10 的语言文件名必须是 ll_CC.lang（如 en_US.lang、zh_CN.lang），'{parts[3]}' 不会被加载")
            try:
                text = entries[path]().decode("utf-8-sig")
            except (UnicodeDecodeError, ValueError) as exc:
                report.add("error", path, f"语言文件不是 UTF-8: {exc}")
                continue
            for no, line in enumerate(text.splitlines(), 1):
                s = line.strip()
                if s and not s.startswith("#") and "=" not in s:
                    report.add("error", path, f"第 {no} 行不是 键=值：{s[:60]}")
            continue
        if legacy and parts[0] == "data":
            counts["data"] += 1
            report.add("warning", path, "1.7.10 没有数据包，data/ 下的文件不会被加载（配方、掉落等在代码里用 GameRegistry 注册）")
            continue
        if legacy and parts[0] == "assets" and len(parts) >= 4 and parts[2] in ("models", "blockstates") and path.endswith(".json"):
            counts[parts[2]] += 1
            report.add("warning", path, "1.7.10 不读取 JSON 模型/方块状态；纹理在代码里用 setBlockTextureName/setTextureName 指定")
            continue
        if legacy and parts[0] == "assets" and len(parts) == 4 and parts[2] == "lang" and path.endswith(".json"):
            counts["lang"] += 1
            report.add("warning", path, "1.7.10 不读取 JSON 语言文件，需用 ll_CC.lang（键=值）")
            continue
        if path.endswith(".png") and len(parts) >= 4 and parts[0] == "assets" and parts[2] == "textures":
            counts["textures"] += 1
            if legacy and len(parts) > 4 and parts[3] in ("block", "item"):
                report.add("warning", path, f"1.7.10 的纹理目录是 textures/{parts[3]}s/，'{parts[3]}/' 下的纹理不会被 modid:名称 引用找到")
            try:
                info = read_png_info(entries[path]())
            except ValueError as exc:
                report.add("error", path, f"PNG 无效: {exc}")
                continue
            tex_id = f"{parts[1]}:{'/'.join(parts[3:])[:-4]}"
            textures[tex_id] = {"w": info.width, "h": info.height, "alpha": info.has_alpha, "path": path}
            if max(info.width, info.height) > MAX_TEXTURE_EDGE:
                report.add("warning", path, f"纹理尺寸过大 {info.width}x{info.height}")
            category = parts[3] if len(parts) > 4 else ""
            if category in ("block", "item", "blocks", "items"):
                mcmeta = path + ".mcmeta"
                if info.width != info.height:
                    if mcmeta not in names:
                        report.add("error", path, f"方块/物品纹理非正方形 {info.width}x{info.height} 且没有 .mcmeta 动画定义")
                    elif info.height % info.width != 0:
                        report.add("error", path, f"动画纹理高度 {info.height} 不是宽度 {info.width} 的整数倍")
                if info.width & (info.width - 1):
                    report.add("warning", path, f"纹理宽度 {info.width} 不是 2 的幂")
        elif path.endswith(".png.mcmeta") and parts[0] == "assets":
            counts["mcmeta"] += 1
            meta = _load_json(report, path, entries[path])
            png = path[: -len(".mcmeta")]
            if png not in names:
                report.add("error", path, ".mcmeta 没有对应的 PNG")
            elif isinstance(meta, dict) and "animation" in meta:
                anim = meta["animation"]
                try:
                    info = read_png_info(entries[png]())
                    fw = int(anim.get("width", info.width)) if isinstance(anim, dict) else info.width
                    fh = int(anim.get("height", fw)) if isinstance(anim, dict) else info.width
                    frames = (info.height // max(fh, 1)) * (info.width // max(fw, 1))
                    ft = anim.get("frametime", 1) if isinstance(anim, dict) else 1
                    if not isinstance(ft, int) or ft < 1:
                        report.add("error", path, "frametime 必须是正整数")
                    for fr in (anim.get("frames") or []) if isinstance(anim, dict) else []:
                        idx = fr.get("index") if isinstance(fr, dict) else fr
                        if not isinstance(idx, int) or idx < 0 or idx >= frames:
                            report.add("error", path, f"动画帧索引 {idx} 超出范围 (共 {frames} 帧)")
                except ValueError:
                    pass
        elif path.endswith(".json") and parts[0] == "assets" and len(parts) >= 4 and parts[2] == "models":
            counts["models"] += 1
            models.add(f"{parts[1]}:{'/'.join(parts[3:])[:-5]}")
        elif path.endswith(".json") and parts[0] == "assets" and len(parts) >= 4 and parts[2] == "blockstates":
            counts["blockstates"] += 1
        elif path.endswith(".json") and parts[0] == "assets" and len(parts) == 4 and parts[2] == "lang":
            counts["lang"] += 1
            lang = _load_json(report, path, entries[path])
            if lang is not None and (not isinstance(lang, dict) or not all(isinstance(v, str) for v in lang.values())):
                report.add("error", path, "语言文件必须是 键→字符串 的 JSON 对象")
        elif parts[0] == "data" and len(parts) >= 4:
            counts["data"] += 1
            folder = parts[2]
            if style == "singular":
                if folder in PLURAL_TO_SINGULAR:
                    report.add("error", path, f"该版本数据目录应为 '{PLURAL_TO_SINGULAR[folder]}/'，'{folder}/' 不会被加载")
                if folder == "tags" and parts[3] in TAG_PLURAL_TO_SINGULAR:
                    report.add("error", path, f"该版本标签目录应为 'tags/{TAG_PLURAL_TO_SINGULAR[parts[3]]}/'")
            else:
                singular = {v: k for k, v in PLURAL_TO_SINGULAR.items()}
                if folder in singular:
                    report.add("error", path, f"该版本数据目录应为 '{singular[folder]}/'，'{folder}/' 不会被加载")
                tag_singular = {v: k for k, v in TAG_PLURAL_TO_SINGULAR.items()}
                if folder == "tags" and parts[3] in tag_singular:
                    report.add("error", path, f"该版本标签目录应为 'tags/{tag_singular[parts[3]]}/'")
            if path.endswith(".json"):
                _load_json(report, path, entries[path])

    def check_texture_ref(src: str, ref: str) -> None:
        if ref.startswith("#"):
            return
        ns, p = _split_ref(ref)
        if ns == mod_id:
            if f"{ns}:{p}" not in textures:
                report.add("error", src, f"引用的纹理 {ns}:{p} 不存在 (assets/{ns}/textures/{p}.png)")
        elif ns == "minecraft":
            report.add("info", src, f"原版纹理引用 {ns}:{p}（未校验）")
        elif ns not in external:
            report.add("warning", src, f"纹理引用了未声明依赖的命名空间 {ns}")

    def check_model_ref(src: str, ref: str) -> None:
        ns, p = _split_ref(ref)
        if ns == mod_id:
            if f"{ns}:{p}" not in models:
                report.add("error", src, f"引用的模型 {ns}:{p} 不存在")
        elif ns == "minecraft":
            if p not in KNOWN_VANILLA_MODEL_PARENTS:
                report.add("info", src, f"原版模型引用 {ns}:{p}（未校验）")
        elif ns not in external:
            report.add("warning", src, f"模型引用了未声明依赖的命名空间 {ns}")

    for path in sorted(names):
        parts = path.split("/")
        if not (path.endswith(".json") and parts[0] == "assets" and len(parts) >= 4):
            continue
        if parts[2] == "models":
            m = _load_json(report, path, entries[path])
            if not isinstance(m, dict):
                if m is not None:
                    report.add("error", path, "模型必须是 JSON 对象")
                continue
            if isinstance(m.get("parent"), str):
                check_model_ref(path, m["parent"])
            for v in (m.get("textures") or {}).values() if isinstance(m.get("textures"), dict) else []:
                if isinstance(v, str):
                    check_texture_ref(path, v)
        elif parts[2] == "blockstates":
            bs = _load_json(report, path, entries[path])
            if not isinstance(bs, dict):
                continue
            refs: list[str] = []

            def collect(v):
                if isinstance(v, dict) and isinstance(v.get("model"), str):
                    refs.append(v["model"])
                elif isinstance(v, list):
                    for x in v:
                        collect(x)

            for v in (bs.get("variants") or {}).values():
                collect(v)
            for part in bs.get("multipart") or []:
                if isinstance(part, dict):
                    collect(part.get("apply"))
            if not refs:
                report.add("error", path, "blockstate 没有 variants/multipart 模型")
            for r in refs:
                check_model_ref(path, r)
            name = parts[-1][:-5]
            if parts[1] == mod_id and f"{mod_id}:item/{name}" not in models:
                report.add("warning", path, f"方块 {name} 没有物品模型 models/item/{name}.json")

    if "pack.mcmeta" in names:
        meta = _load_json(report, "pack.mcmeta", entries["pack.mcmeta"])
        pf = meta.get("pack", {}).get("pack_format") if isinstance(meta, dict) else None
        if expected_pack and pf is not None and pf != expected_pack:
            report.add("warning", "pack.mcmeta", f"pack_format={pf}，该版本预期 {expected_pack}")
    if counts["lang"] == 0 and counts["textures"] > 0:
        report.add("warning", f"assets/{mod_id}/lang", "有纹理但没有语言文件")
    report.stats = counts
    return report
