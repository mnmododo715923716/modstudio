import os
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["MODSTUDIO_NO_AUTOAPP"] = "1"


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MODSTUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODSTUDIO_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("MODSTUDIO_SUPERVISOR_TOKEN", "s" * 40)
    monkeypatch.setenv("MODSTUDIO_PROFILES_DIR", str(ROOT / "profiles"))
    monkeypatch.setenv("MODSTUDIO_DB_VOLUME_DIR", str(tmp_path / "volume"))  # not the real /db
    monkeypatch.delenv("MODSTUDIO_DB_DIR", raising=False)
    for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "MODSTUDIO_PROVIDER_AUTH"):
        monkeypatch.delenv(k, raising=False)
    from modstudio.config import load_settings
    return load_settings()


@pytest.fixture()
def app(settings):
    import app as appmod
    return appmod.create_app(settings)


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        yield c


class Session:
    def __init__(self, client, csrf):
        self.c, self.csrf = client, csrf

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, **kw):
        kw.setdefault("headers", {})["X-CSRF-Token"] = self.csrf
        return self.c.post(url, **kw)


@pytest.fixture()
def login(client):
    from modstudio import auth

    def _login(name="alice", admin=False):
        try:
            auth.create_user(name, "pw-" + name + "-12345", is_admin=admin)
        except ValueError:
            pass
        client.cookies.clear()
        r = client.post("/api/auth/login", json={"username": name, "password": "pw-" + name + "-12345"})
        assert r.status_code == 200, r.text
        return Session(client, r.json()["csrf"])
    return _login


SUP = {"Authorization": "Bearer " + "s" * 40}


def fake_class(marker: bytes = b"", major: int = 61, extra: bytes = b"") -> bytes:
    """Bytes that look like a class file header plus constant-pool-ish payload."""
    return b"\xca\xfe\xba\xbe\x00\x00" + major.to_bytes(2, "big") + marker + extra


def make_forge_jar(path: Path, mod_id="orepro", version="0.1.0", loader="forge", major=61, annotate=True, extra_files=None):
    meta = "META-INF/mods.toml" if loader == "forge" else "META-INF/neoforge.mods.toml"
    dep = "forge" if loader == "forge" else "neoforge"
    toml = (f'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="ARR"\n[[mods]]\nmodId="{mod_id}"\nversion="{version}"\ndisplayName="X"\n'
            f'[[dependencies.{mod_id}]]\nmodId="{dep}"\nmandatory=true\nversionRange="[47,)"\nordering="NONE"\nside="BOTH"\n'
            f'[[dependencies.{mod_id}]]\nmodId="minecraft"\nmandatory=true\nversionRange="[1.20.1,1.21)"\nordering="NONE"\nside="BOTH"\n')
    marker = (b"Lnet/minecraftforge/fml/common/Mod;" if loader == "forge" else b"Lnet/neoforged/fml/common/Mod;") if annotate else b""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        z.writestr(meta, toml)
        z.writestr(f"com/x/{mod_id}/Main.class", fake_class(marker, major, mod_id.encode()))
        z.writestr(f"assets/{mod_id}/lang/en_us.json", "{}")
        for name, data in (extra_files or {}).items():
            z.writestr(name, data)
    return path


def make_fabric_jar(path: Path, mod_id="orepro", named_refs=False, major=61):
    import json
    meta = {"schemaVersion": 1, "id": mod_id, "version": "0.1.0", "entrypoints": {"main": ["com.x.Main"]},
            "depends": {"fabricloader": ">=0.20.1", "minecraft": "~1.20.1"}}
    body = b"net/minecraft/world/item/Item" if named_refs else b"net/minecraft/class_1792"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        z.writestr("fabric.mod.json", json.dumps(meta))
        z.writestr("com/x/Main.class", fake_class(b"", major, body))
        z.writestr(f"assets/{mod_id}/lang/en_us.json", "{}")
    return path
