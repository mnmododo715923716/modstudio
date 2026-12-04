"""Validation of user-supplied identifiers used in paths, packages and metadata."""
from __future__ import annotations

import re

MOD_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
PACKAGE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9_]{0,63}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}$")
HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
RESOURCE_NAME_RE = re.compile(r"^[a-z0-9_.-]+$")
RESOURCE_PATH_RE = re.compile(r"^[a-z0-9_./-]+$")

JAVA_KEYWORDS = set(
    "abstract assert boolean break byte case catch char class const continue default do double else enum extends "
    "final finally float for goto if implements import instanceof int interface long native new package private "
    "protected public return short static strictfp super switch synchronized this throw throws transient try void "
    "volatile while true false null var record yield sealed permits".split()
)
RESERVED_MOD_IDS = {"minecraft", "forge", "neoforge", "fabric", "fabricloader", "fabric-api", "java", "mcp", "examplemod", "modid"}


def validate_mod_id(mod_id: str) -> str:
    if not MOD_ID_RE.match(mod_id or ""):
        raise ValueError("Mod ID 只能使用小写字母、数字和下划线，以字母开头，长度 2–64")
    if mod_id in RESERVED_MOD_IDS:
        raise ValueError(f"Mod ID '{mod_id}' 为保留名称")
    return mod_id


def validate_package(pkg: str) -> str:
    if not PACKAGE_RE.match(pkg or "") or len(pkg) > 128:
        raise ValueError("包名格式应类似 com.example.mymod（小写，至少两段）")
    for part in pkg.split("."):
        if part in JAVA_KEYWORDS:
            raise ValueError(f"包名段 '{part}' 是 Java 关键字")
    return pkg


def validate_version(v: str) -> str:
    if not VERSION_RE.match(v or ""):
        raise ValueError("版本号格式无效")
    return v


def class_name_for(mod_id: str) -> str:
    name = "".join(p[:1].upper() + p[1:] for p in mod_id.split("_") if p)
    if not name or not name[0].isalpha():
        name = "Mod" + name
    name = re.sub(r"[^A-Za-z0-9_]", "", name)
    if not CLASS_RE.match(name):
        raise ValueError("cannot derive class name")
    return name + "Mod" if not name.endswith("Mod") else name


def default_package(mod_id: str) -> str:
    return f"com.modstudio.{mod_id}"
