"""Task-scoped virtual display: Xvfb + evilwm on DISPLAY=:99 with Mesa llvmpipe.

Started and monitored by the runner, torn down with the container. Never connects to
a host X11/Wayland socket. If the provided MCP manages its own display server, set
MODSTUDIO_DESKTOP=off and let the MCP do it.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class DesktopState:
    ready: bool
    display: str
    renderer: str = ""
    gl_version: str = ""
    detail: str = ""
    pids: tuple[int, ...] = ()

    def as_dict(self) -> dict:
        return {"ready": self.ready, "display": self.display, "renderer": self.renderer,
                "gl_version": self.gl_version, "detail": self.detail}


class Desktop:
    def __init__(self, display: str = ":99", geometry: str = "1280x720x24", log_dir: str = "/tmp/modstudio"):
        self.display = display
        self.geometry = geometry
        self.log_dir = Path(log_dir)
        self.procs: list[subprocess.Popen] = []

    def env(self) -> dict:
        e = dict(os.environ)
        e.update({"DISPLAY": self.display, "XAUTHORITY": str(self.log_dir / "Xauthority"),
                  "LIBGL_ALWAYS_SOFTWARE": "1", "GALLIUM_DRIVER": "llvmpipe", "XDG_RUNTIME_DIR": "/tmp/modstudio/xdg"})
        return e

    def start(self, timeout: float = 20.0) -> DesktopState:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        Path("/tmp/modstudio/xdg").mkdir(parents=True, exist_ok=True, mode=0o700)
        if not shutil.which("Xvfb"):
            return DesktopState(False, self.display, detail="Xvfb 未安装")
        num = self.display.lstrip(":")
        lock = Path(f"/tmp/.X{num}-lock")
        if lock.exists():
            lock.unlink()
        xauth = self.log_dir / "Xauthority"
        cookie = os.urandom(16).hex()
        subprocess.run(["xauth", "-f", str(xauth), "add", self.display, ".", cookie], check=False, capture_output=True)
        xlog = open(self.log_dir / "xvfb.log", "ab")
        self.procs.append(subprocess.Popen(
            ["Xvfb", self.display, "-screen", "0", self.geometry, "-nolisten", "tcp", "-auth", str(xauth), "+extension", "GLX", "+render", "-noreset"],
            stdout=xlog, stderr=xlog, start_new_session=True))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.procs[0].poll() is not None:
                return DesktopState(False, self.display, detail=f"Xvfb 退出 code={self.procs[0].returncode}: {self._tail('xvfb.log')}")
            if subprocess.run(["xdpyinfo"], env=self.env(), capture_output=True).returncode == 0:
                break
            time.sleep(0.3)
        else:
            return DesktopState(False, self.display, detail="等待 Xvfb 就绪超时")
        # Any window manager will do; evilwm needs only basic X libraries (openbox pulled ghostscript/cups/libheif).
        # Its default font is not in xfonts-base; without a usable font it exits at once.
        wlog = open(self.log_dir / "wm.log", "ab")
        self.procs.append(subprocess.Popen(["evilwm", "-fn", "fixed"], env=self.env(), stdout=wlog, stderr=wlog, start_new_session=True))
        return self.check()

    def check(self) -> DesktopState:
        pids = tuple(p.pid for p in self.procs if p.poll() is None)
        if subprocess.run(["xdpyinfo"], env=self.env(), capture_output=True).returncode != 0:
            return DesktopState(False, self.display, detail="xdpyinfo 无法连接显示", pids=pids)
        gl = subprocess.run(["glxinfo", "-B"], env=self.env(), capture_output=True, text=True, timeout=30)
        renderer = re.search(r"OpenGL renderer string:\s*(.+)", gl.stdout)
        version = re.search(r"OpenGL (?:core profile )?version string:\s*(.+)", gl.stdout)
        if gl.returncode != 0 or not renderer:
            return DesktopState(False, self.display, detail=f"GLX 不可用: {gl.stderr[-300:]}", pids=pids)
        wm_alive = len(self.procs) > 1 and self.procs[1].poll() is None
        return DesktopState(True, self.display, renderer.group(1).strip(), version.group(1).strip() if version else "",
                            detail="" if wm_alive else f"窗口管理器未运行: {self._tail('wm.log')}", pids=pids)

    def stop(self) -> None:
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        self.procs.clear()

    def _tail(self, name: str) -> str:
        try:
            return (self.log_dir / name).read_text(errors="replace")[-300:]
        except OSError:
            return ""
