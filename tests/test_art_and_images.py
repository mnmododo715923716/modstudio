import base64
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from msshared import resources
from msshared.profiles import load_profiles
from runner import arttool, imagegen

PROFILES = load_profiles(Path(__file__).resolve().parent.parent / "profiles")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    (tmp_path / ".modstudio").mkdir()
    (tmp_path / ".modstudio" / "project.json").write_text(json.dumps({"mod_id": "orepro", "profile_id": "forge-1.20.1", "minecraft": "1.20.1"}))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*argv):
    assert arttool.main(list(argv)) == 0


def test_generated_assets_are_valid_pixel_art(project, capsys):
    run("texture", "item", "raw_tin", "--shape", "raw", "--palette", "tin")
    run("texture", "item", "tin_ingot", "--shape", "ingot", "--palette", "tin", "--size", "32")
    run("texture", "block", "tin_ore", "--shape", "ore", "--palette", "tin", "--size", "64")
    run("texture", "block", "glow", "--shape", "storage", "--colors", "#101010,#404040,#808080,#c0c0c0", "--frames", "4")
    run("machine", "ore_processor", "--frames", "4")
    run("gui", "ore_processor", "--slots", "in:56,35", "out:116,35", "--arrow", "79,34", "--energy", "10,16", "--flame", "56,53", "--buttons")
    run("icon", "status_ok", "--glyph", "check", "--palette", "emerald")
    run("models", "block", "ore_processor", "--type", "orientable", "--lit")
    run("models", "block", "tin_ore")
    run("models", "block", "glow")
    run("models", "item", "raw_tin")
    run("models", "item", "tin_ingot")
    run("lang", "set", "block.orepro.ore_processor", "Ore Processor", "--zh", "矿石加工机")
    tex = project / "src/main/resources/assets/orepro/textures"
    for rel, size in (("item/raw_tin.png", (16, 16)), ("item/tin_ingot.png", (32, 32)), ("block/tin_ore.png", (64, 64)),
                      ("block/glow.png", (16, 64)), ("block/ore_processor_front_on.png", (16, 64)), ("gui/ore_processor.png", (256, 256))):
        with Image.open(tex / rel) as im:
            assert im.size == size and im.mode == "RGBA", rel
    with Image.open(tex / "item/raw_tin.png") as im:
        assert im.getextrema()[3][0] == 0, "item icons need transparent background"
    assert json.loads((tex / "block/glow.png.mcmeta").read_text())["animation"]["frametime"] == 4
    layout = json.loads((project / "docs/art/ore_processor.gui.json").read_text())
    assert layout["sprites"]["progress_arrow"]["u"] == 176 and "player_inventory" in layout
    bs = json.loads((project / "src/main/resources/assets/orepro/blockstates/ore_processor.json").read_text())
    assert "facing=east,lit=true" in bs["variants"]
    lang = json.loads((project / "src/main/resources/assets/orepro/lang/zh_cn.json").read_text(encoding="utf-8"))
    assert lang["block.orepro.ore_processor"] == "矿石加工机"
    rep = resources.validate(resources.entries_from_dirs([project / "src/main/resources"]), mod_id="orepro", profile=PROFILES["forge-1.20.1"])
    assert rep.ok, [f.as_dict() for f in rep.errors]
    assert rep.stats["textures"] >= 10 and rep.stats["mcmeta"] == 2


def test_colour_adjustment_changes_output(project):
    run("texture", "item", "a", "--shape", "gem", "--palette", "diamond", "--seed", "1")
    run("texture", "item", "b", "--shape", "gem", "--palette", "diamond", "--seed", "1", "--hue", "120")
    tex = project / "src/main/resources/assets/orepro/textures/item"
    assert Image.open(tex / "a.png").tobytes() != Image.open(tex / "b.png").tobytes()


def test_invalid_names_rejected(project):
    with pytest.raises(SystemExit):
        arttool.main(["texture", "item", "Bad Name"])


def _png_bytes(color=(200, 30, 30, 255), bg=(255, 255, 255, 255)):
    im = Image.new("RGBA", (256, 256), bg)
    for y in range(256):
        for x in range(256):
            if (x - 128) ** 2 + (y - 128) ** 2 <= 70 ** 2:  # round subject on an opaque white background
                im.putpixel((x, y), color)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


class FakeImages(BaseHTTPRequestHandler):
    calls = []
    fail_first = 0

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeImages.calls.append({"path": self.path, "auth": self.headers.get("authorization"), "body": body})
        if FakeImages.fail_first > 0:
            FakeImages.fail_first -= 1
            self.send_response(503)
            self.end_headers()
            return
        if body.get("prompt") == "bad":
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error":"bad prompt"}')
            return
        out = json.dumps({"data": [{"b64_json": base64.b64encode(_png_bytes()).decode()}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture()
def image_server(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeImages)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(imagegen.time, "sleep", lambda s: None)
    FakeImages.calls.clear()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_image_provider_protocol_retry_and_postprocess(image_server, project, monkeypatch):
    cfg = imagegen.ImageProviderConfig(True, "openai_images", image_server, "img-key", "img-model")
    FakeImages.fail_first = 1
    raw = imagegen.generate(cfg, "a red gem")
    assert len(FakeImages.calls) == 2  # one retry after 503
    req = FakeImages.calls[-1]
    assert req["path"] == "/v1/images/generations" and req["auth"] == "Bearer img-key"
    assert req["body"]["model"] == "img-model" and req["body"]["response_format"] == "b64_json"
    art = imagegen.to_pixel_art(imagegen.decode_validated(raw), 16)
    assert art.size == (16, 16) and art.mode == "RGBA"
    assert art.getpixel((0, 0))[3] == 0 and art.getpixel((8, 8))[3] == 255, "white background removed, subject kept"
    with pytest.raises(imagegen.ImageProviderError):
        imagegen.generate(cfg, "bad")  # 400 is not retried
    for k, v in {"IMAGE_API_ENABLED": "1", "IMAGE_API_BASE_URL": image_server, "IMAGE_API_KEY": "img-key", "IMAGE_MODEL_ID": "img-model"}.items():
        monkeypatch.setenv(k, v)
    run("gen", "item", "ruby", "--prompt", "a red gem", "--size", "32")
    with Image.open(project / "src/main/resources/assets/orepro/textures/item/ruby.png") as im:
        assert im.size == (32, 32)
    prov = json.loads((project / "docs/art/ruby.gen.json").read_text())
    assert prov["model"] == "img-model" and "img-key" not in json.dumps(prov)


def test_image_provider_disabled_and_invalid_data():
    cfg = imagegen.ImageProviderConfig(False, "openai_images", "", "", "")
    with pytest.raises(imagegen.ImageProviderError):
        imagegen.generate(cfg, "x")
    assert imagegen.ImageProviderConfig(True, "comfyui", "https://x", "", "m").problems()
    with pytest.raises(imagegen.ImageProviderError):
        imagegen.decode_validated(b"GIF89a....")
