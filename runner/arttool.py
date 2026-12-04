"""mcart — procedural Minecraft pixel art and resource JSON for the current project.

Examples (run inside /workspace):
  mcart palettes
  mcart texture item raw_tin --shape ingot --palette tin
  mcart texture block tin_ore --shape ore --palette tin --size 16
  mcart texture block tin_block --shape storage --colors "#3b4a52,#5f7681,#8fa9b3,#c6d8de,#eef6f8"
  mcart machine ore_processor --palette machine --accent energy --frames 4
  mcart gui ore_processor --slots in:56,35 out:116,35 fuel:56,53 --arrow 79,34 --energy 10,16
  mcart icon status_ok --glyph check --palette emerald
  mcart models block ore_processor --type orientable --lit
  mcart models item raw_tin
  mcart lang set block.<modid>.ore_processor "Ore Processor" --zh "矿石加工机"
  mcart list
  mcart gen item ruby --prompt "a red faceted gem, pixel art"   (only when IMAGE_API_ENABLED=1)
All writes go under src/main/resources/assets/<modid>/; output is a JSON summary.
"""
from __future__ import annotations

import argparse
import colorsys
import json
import math
import random
import re
import sys
from pathlib import Path

from PIL import Image

PALETTES: dict[str, list[str]] = {
    "iron": ["#3a3a3a", "#6b6b6b", "#a8a8a8", "#d8d8d8", "#ffffff"],
    "copper": ["#4b2513", "#8a4a26", "#c26b3c", "#e49a6b", "#f6c9a6"],
    "gold": ["#5c3a05", "#a8700b", "#e6b323", "#fbe26a", "#fffbd0"],
    "tin": ["#2f3a40", "#5a6b73", "#8ea3ab", "#c3d3d8", "#eef5f7"],
    "silver": ["#3b4048", "#6e7682", "#a9b1bd", "#d9dfe7", "#ffffff"],
    "lead": ["#1f2130", "#3c3f5a", "#5f6387", "#8b8fb3", "#b9bcd6"],
    "diamond": ["#0b4f4a", "#1a9c92", "#4fe0d2", "#a8f5ec", "#ecfffc"],
    "emerald": ["#04381b", "#0b7a36", "#17c25a", "#6df29a", "#d2ffe1"],
    "redstone": ["#3d0000", "#7a0000", "#c20e0e", "#ff4a3a", "#ffb2a3"],
    "lapis": ["#0d1a4d", "#1f3a99", "#345ec9", "#6d93f0", "#bcd0ff"],
    "amethyst": ["#2c1650", "#5a2f97", "#8d5bd1", "#bf94f0", "#eedcff"],
    "obsidian": ["#07040d", "#170f26", "#2c1d47", "#4a3570", "#6e5699"],
    "stone": ["#3d3d3d", "#5f5f5f", "#7f7f7f", "#9b9b9b", "#b7b7b7"],
    "deepslate": ["#1e1e23", "#33333a", "#4a4a52", "#64646d", "#80808a"],
    "wood": ["#3b2611", "#6b4520", "#9c6a35", "#c49455", "#e3bf86"],
    "machine": ["#1d2329", "#38424c", "#5b6874", "#8796a3", "#c0ccd6"],
    "energy": ["#03263a", "#06628f", "#0ea5e9", "#67e8f9", "#e0fbff"],
    "fire": ["#4a0d00", "#a12a00", "#f06a00", "#ffb300", "#fff2a8"],
    "slime": ["#1b3d0f", "#367a1f", "#58b83a", "#8fe36a", "#d4ffc2"],
}
SIZES = (16, 32, 64)
GUI_BASE = (198, 198, 198, 255)
GUI_LIGHT = (255, 255, 255, 255)
GUI_DARK = (85, 85, 85, 255)
GUI_EDGE = (0, 0, 0, 255)
SLOT_BG = (139, 139, 139, 255)
SLOT_DARK = (55, 55, 55, 255)


# ---------------------------------------------------------------- project context
def project_ctx() -> dict:
    root = Path.cwd()
    for cand in [root, *root.parents]:
        pj = cand / ".modstudio" / "project.json"
        if pj.exists():
            meta = json.loads(pj.read_text(encoding="utf-8"))
            meta["root"] = cand
            return meta
    raise SystemExit("找不到 .modstudio/project.json：请在项目目录（/workspace）内运行 mcart")


def assets_dir(ctx: dict) -> Path:
    return ctx["root"] / "src" / "main" / "resources" / "assets" / ctx["mod_id"]


def mc_ge(version: str, other: str) -> bool:
    def key(v):
        return [int(x) for x in re.findall(r"\d+", v)]
    return key(version) >= key(other)


def legacy(ctx: dict) -> bool:
    """Minecraft before 1.8 (1.7.10): textures/blocks|items, ll_CC.lang files, no JSON models."""
    return not mc_ge(ctx["minecraft"], "1.8")


def tex_folder(ctx: dict, kind: str) -> str:
    return (kind + "s") if legacy(ctx) else kind


def tex_ref(ctx: dict, kind: str, name: str) -> str:
    """How code/models refer to the texture: 1.7.10 setTextureName("modid:name") looks in textures/<kind>s/."""
    return f"{ctx['mod_id']}:{name}" if legacy(ctx) else f"{ctx['mod_id']}:{kind}/{name}"


NAME_RE = re.compile(r"^[a-z0-9_]+$")


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise SystemExit(f"名称 '{name}' 只能用小写字母、数字和下划线")
    return name


# ---------------------------------------------------------------- colour helpers
def hex_rgba(h: str, a: int = 255) -> tuple[int, int, int, int]:
    h = h.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        raise SystemExit(f"颜色格式错误: {h}")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a


def adjust(c, hue: float = 0.0, sat: float = 1.0, light: float = 1.0):
    r, g, b, a = c
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    h = (h + hue / 360.0) % 1.0
    s = max(0.0, min(1.0, s * sat))
    l = max(0.0, min(1.0, l * light))
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return round(r * 255), round(g * 255), round(b * 255), a


def resolve_palette(args) -> list[tuple]:
    if getattr(args, "colors", None):
        ramp = [hex_rgba(x) for x in args.colors.split(",") if x.strip()]
        if len(ramp) < 3:
            raise SystemExit("--colors 至少需要 3 个颜色（从暗到亮）")
    else:
        name = getattr(args, "palette", None) or "iron"
        if name not in PALETTES:
            raise SystemExit(f"未知调色板 {name}；可用: {', '.join(PALETTES)}")
        ramp = [hex_rgba(x) for x in PALETTES[name]]
    return [adjust(c, getattr(args, "hue", 0.0) or 0.0, getattr(args, "sat", 1.0) or 1.0, getattr(args, "light", 1.0) or 1.0) for c in ramp]


def shade(ramp, t: float):
    t = max(0.0, min(1.0, t))
    return ramp[min(len(ramp) - 1, int(t * (len(ramp) - 1) + 0.5))]


class Canvas:
    def __init__(self, w: int, h: int):
        self.img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        self.px = self.img.load()
        self.w, self.h = w, h

    def set(self, x, y, c):
        if 0 <= x < self.w and 0 <= y < self.h:
            self.px[x, y] = c

    def get(self, x, y):
        return self.px[x, y] if 0 <= x < self.w and 0 <= y < self.h else (0, 0, 0, 0)

    def rect(self, x0, y0, x1, y1, c):
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                self.set(x, y, c)

    def bevel(self, x0, y0, x1, y1, light, dark, fill=None, inset=False):
        if fill:
            self.rect(x0, y0, x1, y1, fill)
        a, b = (dark, light) if inset else (light, dark)
        for x in range(x0, x1 + 1):
            self.set(x, y0, a)
            self.set(x, y1, b)
        for y in range(y0, y1 + 1):
            self.set(x0, y, a)
            self.set(x1, y, b)


def value_noise(w, h, rng, scale=4):
    gw, gh = w // scale + 2, h // scale + 2
    grid = [[rng.random() for _ in range(gw)] for _ in range(gh)]
    out = [[0.0] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            gx, gy = x / scale, y / scale
            x0, y0 = int(gx), int(gy)
            fx, fy = gx - x0, gy - y0
            a = grid[y0][x0] * (1 - fx) + grid[y0][x0 + 1] * fx
            b = grid[y0 + 1][x0] * (1 - fx) + grid[y0 + 1][x0 + 1] * fx
            out[y][x] = a * (1 - fy) + b * fy
    return out


def outline(cv: Canvas, color):
    mask = [[cv.get(x, y)[3] > 0 for x in range(cv.w)] for y in range(cv.h)]
    for y in range(cv.h):
        for x in range(cv.w):
            if mask[y][x]:
                continue
            if any(0 <= x + dx < cv.w and 0 <= y + dy < cv.h and mask[y + dy][x + dx] for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))):
                cv.set(x, y, color)


# ---------------------------------------------------------------- shapes (16-grid, scaled)
def item_mask(shape: str, n: int) -> list[list[bool]]:
    s = n / 16.0
    m = [[False] * n for _ in range(n)]
    for y in range(n):
        for x in range(n):
            u, v = (x + 0.5) / s, (y + 0.5) / s  # 16-grid coordinates
            if shape == "ingot":
                inside = 5 <= v <= 11 and (2 + (11 - v) * 0.5) <= u <= (14 - (v - 5) * 0.5)
            elif shape == "gem":
                inside = abs(u - 8) + abs(v - 8.5) * 0.9 <= 6.2 and v >= 2.5
            elif shape == "dust":
                inside = ((u - 8) ** 2) / 36 + ((v - 11) ** 2) / 12 <= 1 or ((u - 8) ** 2 + (v - 8) ** 2) <= 9
            elif shape == "nugget":
                inside = ((u - 8) ** 2) / 16 + ((v - 9) ** 2) / 9 <= 1
            elif shape == "plate":
                inside = 3 <= u <= 13 and 4 <= v <= 12 and not (u < 4 and v < 5)
            elif shape == "rod":
                inside = abs((u - v)) <= 1.6 and 2 <= u <= 14
            elif shape == "gear":
                r = math.hypot(u - 8, v - 8)
                ang = math.atan2(v - 8, u - 8)
                tooth = math.cos(ang * 8) > 0.2
                inside = (r <= 5.2 or (tooth and r <= 6.8)) and r >= 1.6
            elif shape == "raw":
                inside = ((u - 8) ** 2) / 30 + ((v - 8.5) ** 2) / 22 <= 1 and not ((u - 11) ** 2 + (v - 4) ** 2 < 3)
            else:  # blob
                inside = ((u - 8) ** 2 + (v - 8) ** 2) <= 36
            m[y][x] = inside
    return m


def draw_item(shape: str, ramp, n: int, seed: int) -> Image.Image:
    rng = random.Random(seed)
    cv = Canvas(n, n)
    mask = item_mask(shape, n)
    noise = value_noise(n, n, rng, scale=max(2, n // 8))
    for y in range(n):
        for x in range(n):
            if not mask[y][x]:
                continue
            light = 1 - (x + y) / (2 * n)  # light from top-left
            t = 0.25 + 0.55 * light + (noise[y][x] - 0.5) * 0.25
            cv.set(x, y, shade(ramp[1:], t))
    # rim shading: top-left edge highlight, bottom-right shadow
    for y in range(n):
        for x in range(n):
            if not mask[y][x]:
                continue
            up = y > 0 and mask[y - 1][x]
            left = x > 0 and mask[y][x - 1]
            down = y < n - 1 and mask[y + 1][x]
            right = x < n - 1 and mask[y][x + 1]
            if not up or not left:
                cv.set(x, y, ramp[-1])
            elif not down or not right:
                cv.set(x, y, ramp[1])
    if shape == "gem":
        for i in range(max(1, n // 16)):
            cv.set(int(n * 0.38) + i, int(n * 0.3), (255, 255, 255, 255))
    outline(cv, ramp[0])
    return cv.img


def draw_block(shape: str, ramp, n: int, seed: int, base_ramp=None) -> Image.Image:
    rng = random.Random(seed)
    cv = Canvas(n, n)
    s = n / 16.0
    noise = value_noise(n, n, rng, scale=max(2, n // 8))
    fine = [[rng.random() for _ in range(n)] for _ in range(n)]
    if shape in ("stone", "ore"):
        stone = base_ramp or [hex_rgba(x) for x in PALETTES["stone"]]
        for y in range(n):
            for x in range(n):
                cv.set(x, y, shade(stone, 0.2 + noise[y][x] * 0.6 + (fine[y][x] - 0.5) * 0.2))
        if shape == "ore":
            clusters = max(3, int(4 * s))
            for _ in range(clusters):
                cx, cy = rng.uniform(2 * s, 14 * s), rng.uniform(2 * s, 14 * s)
                r = rng.uniform(1.2, 2.2) * s
                for y in range(n):
                    for x in range(n):
                        d = math.hypot(x + 0.5 - cx, y + 0.5 - cy)
                        if d <= r and fine[y][x] > 0.15:
                            cv.set(x, y, shade(ramp, 0.95 - d / r * 0.6 + (fine[y][x] - 0.5) * 0.2))
                        elif d <= r + 0.8 * s and cv.get(x, y) and fine[y][x] > 0.6:
                            cv.set(x, y, ramp[0])
    elif shape == "planks":
        for y in range(n):
            board = int(y / (4 * s))
            for x in range(n):
                t = 0.35 + 0.3 * math.sin((x + board * 7) * 0.9 / s) * 0.3 + noise[y][x] * 0.3
                cv.set(x, y, shade(ramp, t))
            if y % int(4 * s) == int(4 * s) - 1:
                for x in range(n):
                    cv.set(x, y, ramp[0])
    elif shape == "casing":
        for y in range(n):
            for x in range(n):
                cv.set(x, y, shade(ramp, 0.45 + (noise[y][x] - 0.5) * 0.15))
        cv.bevel(0, 0, n - 1, n - 1, ramp[-1], ramp[0])
        cv.bevel(1, 1, n - 2, n - 2, ramp[3], ramp[1])
        for (rx, ry) in ((2, 2), (13, 2), (2, 13), (13, 13)):
            for dy in range(max(1, int(s))):
                for dx in range(max(1, int(s))):
                    cv.set(int(rx * s) + dx, int(ry * s) + dy, ramp[-1] if dx == dy == 0 else ramp[1])
    else:  # storage
        for y in range(n):
            for x in range(n):
                cv.set(x, y, shade(ramp, 0.35 + noise[y][x] * 0.4 + (fine[y][x] - 0.5) * 0.15))
        cv.bevel(0, 0, n - 1, n - 1, ramp[-1], ramp[0])
        inner = max(2, int(3 * s))
        cv.bevel(inner, inner, n - 1 - inner, n - 1 - inner, ramp[1], ramp[3])
    return cv.img


def draw_machine_face(ramp, accent, n: int, seed: int, face: str, level: float) -> Image.Image:
    img = draw_block("casing", ramp, n, seed)
    cv = Canvas(n, n)
    cv.img = img
    cv.px = img.load()
    s = n / 16.0
    if face == "front":
        x0, y0, x1, y1 = int(4 * s), int(4 * s), int(12 * s) - 1, int(11 * s) - 1
        cv.bevel(x0, y0, x1, y1, ramp[0], ramp[3], fill=(16, 16, 20, 255))
        if level > 0:
            for y in range(y0 + 1, y1):
                for x in range(x0 + 1, x1):
                    wave = 0.5 + 0.5 * math.sin((x / s) * 1.3 + level * 6.28 + (y / s) * 0.4)
                    cv.set(x, y, shade(accent, 0.35 + 0.6 * wave * level))
        else:
            for x in range(x0 + 1, x1):
                cv.set(x, y1 - 1, shade(accent, 0.15))
        lamp = accent[-1] if level > 0 else ramp[1]
        for dx in range(max(1, int(2 * s))):
            for dy in range(max(1, int(s))):
                cv.set(int(7 * s) + dx, int(13 * s) + dy, lamp)
    elif face == "top":
        for i in range(int(4 * s), int(12 * s), max(2, int(2 * s))):
            for x in range(int(4 * s), int(12 * s)):
                cv.set(x, i, ramp[0])
    elif face == "bottom":
        cv.bevel(int(5 * s), int(5 * s), int(11 * s) - 1, int(11 * s) - 1, ramp[1], ramp[3])
    else:  # side: pipe stripe
        for y in range(int(6 * s), int(10 * s)):
            for x in range(int(2 * s), int(14 * s)):
                cv.set(x, y, shade(accent if level > 0 else ramp, 0.3 + 0.1 * ((x // max(1, int(s))) % 2)))
    return cv.img


def upscale(img: Image.Image, n: int) -> Image.Image:
    return img if img.width == n else img.resize((n, img.height * n // img.width), Image.NEAREST)


def save_png(img: Image.Image, path: Path, written: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")
    written.append(str(path))


def save_json(data: dict, path: Path, written: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    written.append(str(path))


def anim_strip(frames: list[Image.Image]) -> Image.Image:
    w, h = frames[0].size
    strip = Image.new("RGBA", (w, h * len(frames)), (0, 0, 0, 0))
    for i, f in enumerate(frames):
        strip.paste(f, (0, i * h))
    return strip


# ---------------------------------------------------------------- commands
def cmd_texture(args) -> dict:
    ctx = project_ctx()
    name = check_name(args.name)
    n = args.size
    ramp = resolve_palette(args)
    seed = args.seed if args.seed is not None else sum(map(ord, name))
    written: list[str] = []
    folder = tex_folder(ctx, "item" if args.kind == "item" else "block")
    if args.kind == "item":
        img = draw_item(args.shape or "ingot", ramp, n, seed)
    else:
        base = [hex_rgba(x) for x in PALETTES[args.base]] if args.base else None
        img = draw_block(args.shape or "storage", ramp, n, seed, base)
    if args.native:
        pass
    path = assets_dir(ctx) / "textures" / folder / f"{name}.png"
    if args.frames and args.frames > 1:
        frames = [img]
        for i in range(1, args.frames):
            phase = math.sin(i / args.frames * math.pi * 2)
            f = img.copy()
            px = f.load()
            for y in range(f.height):
                for x in range(f.width):
                    c = px[x, y]
                    if c[3]:
                        px[x, y] = adjust(c, light=1 + 0.18 * phase)
            frames.append(f)
        save_png(anim_strip(frames), path, written)
        save_json({"animation": {"frametime": args.frametime, "interpolate": False}}, path.with_name(path.name + ".mcmeta"), written)
    else:
        save_png(img, path, written)
    return {"written": written, "texture": tex_ref(ctx, args.kind, name), "size": n}


def cmd_machine(args) -> dict:
    ctx = project_ctx()
    name = check_name(args.name)
    n = args.size
    ramp = resolve_palette(args)
    accent = [hex_rgba(x) for x in PALETTES[args.accent]]
    seed = args.seed if args.seed is not None else sum(map(ord, name))
    tex = assets_dir(ctx) / "textures" / tex_folder(ctx, "block")
    written: list[str] = []
    for face in ("side", "top", "bottom"):
        save_png(draw_machine_face(ramp, accent, n, seed, face, 0.0), tex / f"{name}_{face}.png", written)
    save_png(draw_machine_face(ramp, accent, n, seed, "front", 0.0), tex / f"{name}_front.png", written)
    frames = [draw_machine_face(ramp, accent, n, seed, "front", 0.55 + 0.45 * ((i / max(1, args.frames)) % 1.0)) for i in range(args.frames)]
    on_path = tex / f"{name}_front_on.png"
    if args.frames > 1:
        save_png(anim_strip(frames), on_path, written)
        save_json({"animation": {"frametime": args.frametime, "interpolate": True}}, on_path.with_name(on_path.name + ".mcmeta"), written)
    else:
        save_png(frames[0], on_path, written)
    return {"written": written, "faces": {f: tex_ref(ctx, "block", f"{name}_{f}") for f in ("front", "front_on", "side", "top", "bottom")}}


def _parse_xy(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+),(\d+)", s)
    if not m:
        raise SystemExit(f"坐标格式应为 x,y：{s}")
    return int(m.group(1)), int(m.group(2))


def cmd_gui(args) -> dict:
    ctx = project_ctx()
    name = check_name(args.name)
    W, H = args.width, args.height
    cv = Canvas(256, 256)
    # panel with Minecraft-style double bevel
    cv.rect(1, 1, W - 2, H - 2, GUI_BASE)
    for x in range(2, W - 2):
        cv.set(x, 0, GUI_EDGE)
        cv.set(x, H - 1, GUI_EDGE)
    for y in range(2, H - 2):
        cv.set(0, y, GUI_EDGE)
        cv.set(W - 1, y, GUI_EDGE)
    for p in ((1, 1), (W - 2, 1), (1, H - 2), (W - 2, H - 2)):
        cv.set(*p, GUI_EDGE)
    for x in range(2, W - 3):
        cv.set(x, 1, GUI_LIGHT)
        cv.set(x, 2, GUI_LIGHT)
        cv.set(x + 1, H - 2, GUI_DARK)
        cv.set(x + 1, H - 3, GUI_DARK)
    for y in range(2, H - 3):
        cv.set(1, y, GUI_LIGHT)
        cv.set(2, y, GUI_LIGHT)
        cv.set(W - 2, y + 1, GUI_DARK)
        cv.set(W - 3, y + 1, GUI_DARK)
    layout: dict = {"texture": f"{ctx['mod_id']}:textures/gui/{name}.png", "texture_size": [256, 256],
                    "image_width": W, "image_height": H, "slots": {}, "sprites": {}}

    def slot(x, y, big=False):
        size = 26 if big else 18
        cv.bevel(x - 1, y - 1, x + size - 2, y + size - 2, SLOT_DARK, GUI_LIGHT, fill=SLOT_BG)
        cv.set(x + size - 2, y - 1, SLOT_BG)
        cv.set(x - 1, y + size - 2, SLOT_BG)

    for spec in args.slots or []:
        label, _, xy = spec.partition(":")
        x, y = _parse_xy(xy)
        big = label.startswith("out") and args.big_output
        slot(x - (4 if big else 0), y - (4 if big else 0), big)
        layout["slots"][label] = {"x": x, "y": y, "item_x": x, "item_y": y}
    if args.player_inventory:
        top = H - 83
        for r in range(3):
            for c in range(9):
                slot(8 + c * 18, top + r * 18)
        for c in range(9):
            slot(8 + c * 18, top + 58)
        layout["player_inventory"] = {"x": 8, "y": top, "hotbar_y": top + 58}
        layout["inventory_label_y"] = top - 11
    accent = [hex_rgba(x) for x in PALETTES[args.accent]]
    sprite_y = 0
    if args.arrow:
        ax, ay = _parse_xy(args.arrow)
        aw, ah = 24, 17
        def arrow(ox, oy, color):
            for y in range(ah):
                for x in range(aw):
                    body = 6 <= y <= 10 and x < 15
                    head = x >= 15 and abs(y - 8) <= (aw - x) * 0.9
                    if body or head:
                        cv.set(ox + x, oy + y, color)
        arrow(ax, ay, (139, 139, 139, 255))
        arrow(176, sprite_y, accent[-2])
        layout["sprites"]["progress_arrow"] = {"u": 176, "v": sprite_y, "w": aw, "h": ah, "draw_at": [ax, ay], "fill": "left_to_right"}
        sprite_y += ah + 1
    if args.energy:
        ex, ey = _parse_xy(args.energy)
        ew, eh = 14, 54
        cv.bevel(ex - 1, ey - 1, ex + ew, ey + eh, SLOT_DARK, GUI_LIGHT, fill=(40, 40, 44, 255))
        for y in range(eh):
            for x in range(ew):
                cv.set(176 + x, sprite_y + y, shade(accent, 0.35 + 0.6 * (1 - y / eh) - 0.1 * (x in (0, ew - 1))))
        layout["sprites"]["energy_bar"] = {"u": 176, "v": sprite_y, "w": ew, "h": eh, "draw_at": [ex, ey], "fill": "bottom_to_top"}
        sprite_y += eh + 1
    if args.flame:
        fx, fy = _parse_xy(args.flame)
        fire = [hex_rgba(x) for x in PALETTES["fire"]]
        for y in range(14):
            for x in range(14):
                d = abs(x - 6.5) / (1 + y * 0.45)
                if d < 1.0 and y > 1:
                    cv.set(176 + x, sprite_y + y, shade(fire, 0.4 + 0.5 * (y / 14) - d * 0.3))
                    cv.set(fx + x, fy + y, (139, 139, 139, 255) if d < 0.6 else GUI_BASE)
        layout["sprites"]["flame"] = {"u": 176, "v": sprite_y, "w": 14, "h": 14, "draw_at": [fx, fy], "fill": "top_to_bottom"}
        sprite_y += 15
    if args.buttons:
        bw, bh = 20, 20
        for i, (col_l, col_f) in enumerate(((GUI_LIGHT, GUI_BASE), ((200, 220, 255, 255), (150, 170, 220, 255)), (GUI_DARK, (120, 120, 120, 255)))):
            cv.bevel(176 + i * (bw + 1), 200, 176 + i * (bw + 1) + bw - 1, 200 + bh - 1, col_l, GUI_EDGE, fill=col_f)
        layout["sprites"]["button"] = {"u": 176, "v": 200, "w": bw, "h": bh, "states": ["normal", "hover", "disabled"], "state_stride_u": bw + 1}
    if sprite_y > 199:
        raise SystemExit("GUI 精灵区域溢出（176..255 列）")
    path = assets_dir(ctx) / "textures" / "gui" / f"{name}.png"
    written: list[str] = []
    save_png(cv.img, path, written)
    layout_path = ctx["root"] / "docs" / "art" / f"{name}.gui.json"
    save_json(layout, layout_path, written)
    return {"written": written, "layout": layout,
            "note": "这是 GUI 背景素材；可交互界面仍需目标 Loader 的 Screen/Menu(Container)/数据同步代码，坐标见 layout"}


GLYPHS = {
    "check": ["..........", ".........#", "........##", "#......##.", "##....##..", ".##..##...", "..####....", "...##....."],
    "cross": ["#......#", "##....##", ".##..##.", "..####..", "..####..", ".##..##.", "##....##", "#......#"],
    "warning": ["...##...", "...##...", "..####..", "..#..#..", ".##..##.", ".##..##.", "########", "###..###"],
    "power": ["...##...", ".#.##.#.", "##.##.##", "#..##..#", "#......#", "##....##", ".######.", "..####.."],
    "flame": ["...#....", "..##....", "..###...", ".#####..", ".######.", "########", "########", ".######."],
    "gear": ["..#..#..", ".######.", "##....##", ".#.##.#.", ".#.##.#.", "##....##", ".######.", "..#..#.."],
}


def cmd_icon(args) -> dict:
    ctx = project_ctx()
    name = check_name(args.name)
    ramp = resolve_palette(args)
    g = GLYPHS[args.glyph]
    base = Canvas(16, 16)
    gh, gw = len(g), max(len(r) for r in g)
    ox, oy = (16 - gw) // 2, (16 - gh) // 2
    for y, row in enumerate(g):
        for x, ch in enumerate(row):
            if ch == "#":
                base.set(ox + x, oy + y, shade(ramp, 0.85 - y / gh * 0.5))
    outline(base, ramp[0])
    written: list[str] = []
    save_png(upscale(base.img, args.size), assets_dir(ctx) / "textures" / "gui" / "icons" / f"{name}.png", written)
    return {"written": written}


def cmd_models(args) -> dict:
    ctx = project_ctx()
    if legacy(ctx):
        raise SystemExit(f"Minecraft {ctx['minecraft']} 不使用 JSON 模型/方块状态：方块在代码里用 setBlockTextureName(\"{ctx['mod_id']}:<名称>\")，"
                         f"多面方块重写 registerBlockIcons/getIcon；物品用 setTextureName(\"{ctx['mod_id']}:<名称>\")。纹理放在 textures/blocks 与 textures/items。")
    mod = ctx["mod_id"]
    name = check_name(args.name)
    a = assets_dir(ctx)
    written: list[str] = []
    if args.kind == "item":
        parent = "minecraft:item/handheld" if args.handheld else "minecraft:item/generated"
        save_json({"parent": parent, "textures": {"layer0": f"{mod}:item/{args.texture or name}"}}, a / "models" / "item" / f"{name}.json", written)
    else:
        tex = args.texture or name
        if args.type == "cube_all":
            model = {"parent": "minecraft:block/cube_all", "textures": {"all": f"{mod}:block/{tex}"}}
            save_json(model, a / "models" / "block" / f"{name}.json", written)
            save_json({"variants": {"": {"model": f"{mod}:block/{name}"}}}, a / "blockstates" / f"{name}.json", written)
        elif args.type == "column":
            model = {"parent": "minecraft:block/cube_column", "textures": {"end": f"{mod}:block/{tex}_top", "side": f"{mod}:block/{tex}_side"}}
            save_json(model, a / "models" / "block" / f"{name}.json", written)
            save_json({"variants": {"": {"model": f"{mod}:block/{name}"}}}, a / "blockstates" / f"{name}.json", written)
        else:  # orientable (machine), optionally with lit state
            def orient(front):
                return {"parent": "minecraft:block/orientable_with_bottom", "textures": {
                    "front": f"{mod}:block/{front}", "side": f"{mod}:block/{tex}_side",
                    "top": f"{mod}:block/{tex}_top", "bottom": f"{mod}:block/{tex}_bottom"}}
            save_json(orient(f"{tex}_front"), a / "models" / "block" / f"{name}.json", written)
            if args.lit:
                save_json(orient(f"{tex}_front_on"), a / "models" / "block" / f"{name}_on.json", written)
            rot = {"north": 0, "east": 90, "south": 180, "west": 270}
            variants = {}
            for facing, y in rot.items():
                if args.lit:
                    for lit in ("false", "true"):
                        m = {"model": f"{mod}:block/{name}{'_on' if lit == 'true' else ''}"}
                        if y:
                            m["y"] = y
                        variants[f"facing={facing},lit={lit}"] = m
                else:
                    m = {"model": f"{mod}:block/{name}"}
                    if y:
                        m["y"] = y
                    variants[f"facing={facing}"] = m
            save_json({"variants": variants}, a / "blockstates" / f"{name}.json", written)
        save_json({"parent": f"{mod}:block/{name}"}, a / "models" / "item" / f"{name}.json", written)
    if mc_ge(ctx["minecraft"], "1.21.4"):
        save_json({"model": {"type": "minecraft:model", "model": f"{mod}:{'item' if args.kind == 'item' else 'block'}/{name}"}}, a / "items" / f"{name}.json", written)
    return {"written": written}


def set_lang_line(path: Path, key: str, value: str) -> None:
    """Legacy ll_CC.lang: one key=value per line; replace the key's line or append it."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    value = value.replace("\n", " ")
    for i, line in enumerate(lines):
        if line.split("=", 1)[0] == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def cmd_lang(args) -> dict:
    ctx = project_ctx()
    lang_dir = assets_dir(ctx) / "lang"
    written: list[str] = []
    if legacy(ctx):
        for code, value in (("en_US", args.value), ("zh_CN", args.zh)):
            if value is not None:
                p = lang_dir / f"{code}.lang"
                set_lang_line(p, args.key, value)
                written.append(str(p))
        return {"written": written}
    for code, value in (("en_us", args.value), ("zh_cn", args.zh)):
        if value is None:
            continue
        p = lang_dir / f"{code}.json"
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        data[args.key] = value
        save_json(dict(sorted(data.items())), p, written)
    return {"written": written}


def cmd_list(args) -> dict:
    ctx = project_ctx()
    root = assets_dir(ctx) / "textures"
    out = []
    for p in sorted(root.rglob("*.png")) if root.exists() else []:
        with Image.open(p) as im:
            out.append({"path": p.relative_to(ctx["root"]).as_posix(), "size": list(im.size), "mode": im.mode,
                        "animated": p.with_name(p.name + ".mcmeta").exists()})
    return {"textures": out}


def cmd_gen(args) -> dict:
    """External image model (optional): prompt -> post-processed pixel-art texture."""
    from . import imagegen
    ctx = project_ctx()
    name = check_name(args.name)
    cfg = imagegen.ImageProviderConfig.from_env()
    try:
        raw = imagegen.generate(cfg, args.prompt)
        img = imagegen.to_pixel_art(imagegen.decode_validated(raw), args.size, args.colors, keep_background=(args.kind == "block"))
    except imagegen.ImageProviderError as exc:
        raise SystemExit(f"外部图像生成失败：{exc}（可改用 mcart texture 程序化生成）")
    written: list[str] = []
    folder = tex_folder(ctx, "item" if args.kind == "item" else "block")
    save_png(img, assets_dir(ctx) / "textures" / folder / f"{name}.png", written)
    save_json({"prompt": args.prompt, "model": cfg.model, "protocol": cfg.protocol, "size": args.size, "colors": args.colors,
               "generated_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())},
              ctx["root"] / "docs" / "art" / f"{name}.gen.json", written)
    return {"written": written, "texture": tex_ref(ctx, args.kind, name)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mcart", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def palette_args(p):
        p.add_argument("--palette", default="iron", help="调色板名称，见 mcart palettes")
        p.add_argument("--colors", help="自定义从暗到亮的颜色，如 '#202020,#505050,#909090,#d0d0d0'")
        p.add_argument("--hue", type=float, default=0.0, help="色相偏移（度）")
        p.add_argument("--sat", type=float, default=1.0, help="饱和度倍数")
        p.add_argument("--light", type=float, default=1.0, help="亮度倍数")
        p.add_argument("--seed", type=int)

    sub.add_parser("palettes")
    t = sub.add_parser("texture")
    t.add_argument("kind", choices=["item", "block"])
    t.add_argument("name")
    t.add_argument("--shape", choices=["ingot", "gem", "dust", "nugget", "plate", "rod", "gear", "raw", "blob", "storage", "ore", "stone", "planks", "casing"])
    t.add_argument("--base", choices=list(PALETTES), help="矿石底色调色板（默认 stone）")
    t.add_argument("--size", type=int, choices=SIZES, default=16)
    t.add_argument("--frames", type=int, default=1, help=">1 时生成动画条与 .mcmeta")
    t.add_argument("--frametime", type=int, default=4)
    t.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    palette_args(t)
    m = sub.add_parser("machine")
    m.add_argument("name")
    m.add_argument("--accent", default="energy", choices=list(PALETTES))
    m.add_argument("--size", type=int, choices=SIZES, default=16)
    m.add_argument("--frames", type=int, default=4)
    m.add_argument("--frametime", type=int, default=3)
    palette_args(m)
    m.set_defaults(palette="machine")
    g = sub.add_parser("gui")
    g.add_argument("name")
    g.add_argument("--width", type=int, default=176)
    g.add_argument("--height", type=int, default=166)
    g.add_argument("--slots", nargs="*", help="label:x,y …（物品左上角坐标）")
    g.add_argument("--big-output", action="store_true")
    g.add_argument("--arrow", help="进度箭头位置 x,y")
    g.add_argument("--energy", help="能量条位置 x,y")
    g.add_argument("--flame", help="燃料火焰位置 x,y")
    g.add_argument("--buttons", action="store_true")
    g.add_argument("--no-player-inventory", dest="player_inventory", action="store_false")
    g.add_argument("--accent", default="energy", choices=list(PALETTES))
    i = sub.add_parser("icon")
    i.add_argument("name")
    i.add_argument("--glyph", choices=list(GLYPHS), required=True)
    i.add_argument("--size", type=int, choices=SIZES, default=16)
    palette_args(i)
    md = sub.add_parser("models")
    md.add_argument("kind", choices=["block", "item"])
    md.add_argument("name")
    md.add_argument("--type", choices=["cube_all", "column", "orientable"], default="cube_all")
    md.add_argument("--texture", help="纹理基名（默认同名）")
    md.add_argument("--lit", action="store_true", help="orientable: 生成 lit=true/false 状态")
    md.add_argument("--handheld", action="store_true")
    lg = sub.add_parser("lang")
    lg_sub = lg.add_subparsers(dest="lang_cmd", required=True)
    ls = lg_sub.add_parser("set")
    ls.add_argument("key")
    ls.add_argument("value")
    ls.add_argument("--zh")
    sub.add_parser("list")
    gn = sub.add_parser("gen", help="使用已启用的外部图像模型生成纹理（可选）")
    gn.add_argument("kind", choices=["item", "block"])
    gn.add_argument("name")
    gn.add_argument("--prompt", required=True)
    gn.add_argument("--size", type=int, choices=SIZES, default=16)
    gn.add_argument("--colors", type=int, default=16, help="量化后的调色板颜色数")
    args = ap.parse_args(argv)
    if args.cmd == "palettes":
        out = PALETTES
    else:
        out = {"texture": cmd_texture, "machine": cmd_machine, "gui": cmd_gui, "icon": cmd_icon,
               "models": cmd_models, "lang": cmd_lang, "list": cmd_list, "gen": cmd_gen}[args.cmd](args)
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
