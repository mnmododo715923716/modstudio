#!/usr/bin/env python3
"""Mod Studio host supervisor (stdlib only). Runs on the Docker host: Linux, or WSL2 with
Docker Desktop integration on Windows. No container gets the Docker socket.

Loop:
  docker state → heartbeat → reconcile (cancel / deadline / lost / inactive) → forward events →
  finalize exited containers → collect background launches → claim new task.

Robustness rules (see VERIFICATION §17):
- A Docker query that fails is "unknown", never "empty": no task is finalized or removed on missing data.
- A container is finalized only on inspect evidence that it exited or no longer exists.
- One task's bad event file or failing upload never stops the loop for the other tasks.
- Slow work (seeding a Gradle cache, docker run) happens off the loop, in background launches.
- The result of a run is tied to it by a run id (container label + env + result.json).

The supervisor's token never enters task containers. Image, limits, mounts and the
entry command come from this file and the admin's .env, never from task data.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from modstudio.config import task_container_env  # noqa: E402  (stdlib-only module)
from msshared import proxytoken  # noqa: E402

HEX = re.compile(r"^[0-9a-f]{32}$")
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,39}$")
LABEL = "modstudio.task"
RUN_LABEL = "modstudio.run"
CANCEL_GRACE_S = 25
LOST_GRACE_S = 45
KILL_GRACE_S = 45          # after SIGTERM the runner saves its result; then SIGKILL
INACTIVE_GRACE_S = 60      # a container whose task the web no longer lists is stopped after this
EVENT_READ_BYTES = 4 * 1024 * 1024   # one read window; a longer line is skipped as invalid
EVENT_BATCH = 200
FINAL_DRAIN_BUDGET_S = 20  # per finalize call; the rest continues on the next loop
START_PAUSE_MIN_S, START_PAUSE_MAX_S = 30, 600
NO_SUCH = re.compile(r"no such (container|object)", re.I)
NAME_IN_USE = re.compile(r"is already in use", re.I)


def log(*a) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


class RateLog:
    """The same problem every 2 s must not flood the log: first occurrences, then every Nth."""
    def __init__(self):
        self.counts: dict[str, int] = {}

    def __call__(self, key: str, msg: str, every: int = 50) -> None:
        n = self.counts[key] = self.counts.get(key, 0) + 1
        if n <= 3 or n % every == 0:
            log(msg + (f" (x{n})" if n > 1 else ""))

    def clear(self, key: str) -> None:
        if self.counts.pop(key, 0) > 3:
            log(f"recovered: {key}")


def read_dotenv(path: Path) -> dict:
    """KEY=VALUE lines; no shell expansion. Re-read at every task launch."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
            out[k] = v
    return out


class Config:
    def __init__(self, env_file: Path):
        self.env_file = env_file
        self.reload()

    def reload(self) -> None:
        self.env = {**os.environ, **read_dotenv(self.env_file)}
        e = self.env
        self.url = e.get("MODSTUDIO_INTERNAL_URL", "http://127.0.0.1:8000").rstrip("/")
        self.token = e.get("MODSTUDIO_SUPERVISOR_TOKEN", "")
        self.data_dir = Path(e.get("MODSTUDIO_HOST_DATA_DIR") or e.get("MODSTUDIO_DATA_DIR") or ROOT / "data").resolve()
        self.image = e.get("MODSTUDIO_DEV_IMAGE", "modstudio-devenv:latest")
        self.cpus = e.get("MODSTUDIO_CONTAINER_CPUS", "4")
        self.memory = e.get("MODSTUDIO_CONTAINER_MEMORY", "8g")
        self.pids = int(e.get("MODSTUDIO_CONTAINER_PIDS", "2048"))
        self.tmp_size = e.get("MODSTUDIO_CONTAINER_TMP", "4g")
        self.shm = e.get("MODSTUDIO_CONTAINER_SHM", "512m")
        self.network = e.get("MODSTUDIO_TASK_NETWORK", "modstudio-tasks")
        self.uid = e.get("MODSTUDIO_AGENT_UID", "1000")
        self.gid = e.get("MODSTUDIO_AGENT_GID", "1000")
        self.local_slots = int(e.get("MODSTUDIO_SUPERVISOR_SLOTS", e.get("MODSTUDIO_MAX_CONCURRENCY", "1")))
        self.desktop = e.get("MODSTUDIO_DESKTOP", "on")
        self.cache_volumes = e.get("MODSTUDIO_CACHE_VOLUMES", "0").strip().lower() in ("1", "true", "yes", "on")
        self.session_retention = e.get("MODSTUDIO_SESSION_RETENTION_DAYS", "3650")
        # Credential proxy (security audit finding 6): task containers get a per-task token, not the provider key.
        self.provider_proxy = e.get("MODSTUDIO_PROVIDER_PROXY", "1").strip().lower() not in ("0", "false", "no", "off")
        self.proxy_host = e.get("MODSTUDIO_PROXY_HOST", "modstudio-llmproxy").strip() or "modstudio-llmproxy"
        self.proxy_key = e.get("MODSTUDIO_PROXY_KEY", "").strip()
        if len(self.token) < 32:
            raise SystemExit("MODSTUDIO_SUPERVISOR_TOKEN missing (>=32 chars) in .env")


class Api:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.cfg.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.cfg.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")


class DockerError(RuntimeError):
    """Docker did not give a trustworthy answer (daemon down, timeout, corrupt output)."""


def docker(*args: str, timeout: float = 120, check: bool = False) -> subprocess.CompletedProcess:
    # Explicit UTF-8: on Windows the default locale codec (e.g. GBK) cannot decode docker output.
    cp = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=timeout, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
    if check and cp.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:2])} failed: {cp.stderr.strip()[:500]}")
    return cp


def docker_query(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    """A docker call whose answer decisions depend on: a timeout is a DockerError, never an empty answer."""
    try:
        return docker(*args, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise DockerError(f"docker {' '.join(args[:2])} timed out after {timeout:.0f}s") from exc
    except OSError as exc:  # docker CLI missing / not executable
        raise DockerError(f"docker {' '.join(args[:2])}: {exc}") from exc


class Tracked:
    def __init__(self, task_id: str, container: str, project_id: str = "", deadline: float | None = None, run_id: str | None = None):
        self.task_id = task_id
        self.container = container
        self.project_id = project_id
        self.deadline = deadline
        self.run_id = run_id
        self.container_id = ""
        self.offset = 0            # bytes of events.jsonl already examined (delivered or skipped)
        self.sent_seq = 0          # highest seq the web has acknowledged
        self.started_acked = False
        self.cancel_at: float | None = None
        self.kill_reason: str | None = None
        self.kill_at: float | None = None
        self.inactive_since: float | None = None
        self.invalid_lines = 0
        self.truncated_tail = False
        self.created = time.time()


class PendingLaunch:
    """A claimed task being started in the background (cache seeding, docker run)."""
    def __init__(self, spec: dict, run_id: str, name: str):
        self.spec = spec
        self.run_id = run_id
        self.name = name
        self.result: tuple | None = None   # ("ok", container_id) | ("infra", message) | ("input", message)
        self.thread: threading.Thread | None = None
        self.started = time.time()


class Supervisor:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.api = Api(cfg)
        self.id = self._stable_id()
        self.tracked: dict[str, Tracked] = {}
        self.pending: dict[str, PendingLaunch] = {}
        self.to_release: dict[str, str] = {}     # task id -> reason, until the web confirmed the release
        self.stopping = False
        self.last_hb = 0.0
        self.seed_manifest: dict | None = None
        self.image_id = ""
        self.recent_claims: dict[str, float] = {}
        self.active_ids: set[str] = set()
        self.docker_ok = True
        self.proxy_ok = not cfg.provider_proxy
        self.proxy_detail = "disabled" if not cfg.provider_proxy else "not checked yet"
        self.claim_paused_until = 0.0
        self.start_backoff = 0.0
        self.seed_locks: dict[str, threading.Lock] = {}
        self.seed_locks_guard = threading.Lock()
        self.rlog = RateLog()
        self.progress = {"tick_at": 0.0, "events_forwarded": 0, "invalid_event_lines": 0, "last_error": ""}

    def _stable_id(self) -> str:
        f = self.cfg.data_dir / ".supervisor-id"
        try:
            return f.read_text().strip()
        except OSError:
            sid = f"{socket.gethostname()[:40]}-{secrets.token_hex(4)}"
            self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
            f.write_text(sid)
            return sid

    # ------------------------------------------------------------- docker state
    def list_containers(self) -> dict[str, dict]:
        """Containers this supervisor started. Raises DockerError when Docker cannot answer reliably:
        an unknown state must never be mistaken for "no containers"."""
        # Only containers this supervisor started: another Mod Studio instance on the same Docker host
        # must never have its running tasks adopted or reaped as "orphans" by us.
        cp = docker_query("ps", "-a", "--filter", f"label={LABEL}", "--filter", f"label=modstudio.supervisor={self.id}",
                          "--format", "{{json .}}")
        if cp.returncode != 0:
            raise DockerError(f"docker ps exit {cp.returncode}: {cp.stderr.strip()[:300]}")
        out = {}
        for line in cp.stdout.splitlines():
            if not line.strip():
                continue
            try:
                c = json.loads(line)
            except ValueError as exc:
                raise DockerError(f"docker ps output unreadable: {line[:120]!r}") from exc
            if not isinstance(c, dict):
                raise DockerError(f"docker ps output unexpected: {line[:120]!r}")
            labels = dict(kv.split("=", 1) for kv in str(c.get("Labels", "")).split(",") if "=" in kv)
            tid = labels.get(LABEL, "")
            if HEX.match(tid):
                out[tid] = {"name": c.get("Names"), "id": c.get("ID"), "state": c.get("State"),
                            "project": labels.get("modstudio.project", ""), "run_id": labels.get(RUN_LABEL)}
        return out

    def container_state(self, name: str) -> dict | None:
        """inspect .State of one container: a dict, None when it does not exist, DockerError when unknown."""
        cp = docker_query("inspect", "--format", "{{json .State}}", name, timeout=30)
        if cp.returncode != 0:
            if NO_SUCH.search(cp.stderr or ""):
                return None
            raise DockerError(f"docker inspect {name}: exit {cp.returncode}: {cp.stderr.strip()[:300]}")
        try:
            st = json.loads(cp.stdout or "")
        except ValueError as exc:
            raise DockerError(f"docker inspect {name}: unreadable state") from exc
        if not isinstance(st, dict) or not isinstance(st.get("Status"), str):
            raise DockerError(f"docker inspect {name}: unexpected state")
        return st

    def refresh_image_info(self) -> None:
        """Image id + seed manifest (MCP tools / game-test status) for health reporting.

        Never claims tasks before the configured image is known to exist; failures are
        logged and retried, they never stop the supervisor."""
        cp = docker("image", "inspect", "--format", "{{.Id}}", self.cfg.image)
        image_id = cp.stdout.strip() if cp.returncode == 0 else ""
        if not image_id:
            log(f"dev image {self.cfg.image} not found ({cp.stderr.strip()[:200]}); not claiming tasks")
            self.image_id = ""
            return
        if image_id != self.image_id:
            m = docker("run", "--rm", "--network", "none", "--entrypoint", "cat", self.cfg.image, "/opt/modstudio/seed/manifest.json")
            try:
                manifest = json.loads(m.stdout or "")
                for srv in manifest.get("mcp", {}).values():
                    srv.pop("claude_mcp_get", None)
                self.seed_manifest = manifest
            except (json.JSONDecodeError, AttributeError) as exc:
                self.seed_manifest = {"error": f"cannot read seed manifest: {exc}; {m.stderr[-300:]}"}
            self.image_id = image_id

    def check_proxy(self) -> None:
        """The credential proxy must answer on the task network before any task gets a proxy token instead of a
        provider key. Probed from a throwaway container on that network (the port is not published)."""
        if not self.cfg.provider_proxy:
            self.proxy_ok, self.proxy_detail = True, "disabled"
            return
        if len(self.cfg.proxy_key) < proxytoken.MIN_KEY_LEN:
            self.proxy_ok, self.proxy_detail = False, "MODSTUDIO_PROXY_KEY missing in .env (run scripts/start.ps1 / init_env.sh)"
        elif not self.image_id:
            self.proxy_ok, self.proxy_detail = False, "dev image missing"
        else:
            url = f"http://{self.cfg.proxy_host}:8080/healthz"
            cp = docker("run", "--rm", "--network", self.cfg.network, "--entrypoint", "curl", self.cfg.image, "-sf", "-m", "10", url, timeout=60)
            self.proxy_ok = cp.returncode == 0 and '"ok": true' in cp.stdout.replace('"ok":true', '"ok": true')
            self.proxy_detail = "ok" if self.proxy_ok else f"{url} not healthy (curl exit {cp.returncode}: {(cp.stdout + cp.stderr).strip()[:200]})"
        if not self.proxy_ok:
            self.rlog("proxy", f"credential proxy not ready, not claiming tasks: {self.proxy_detail}")
        else:
            self.rlog.clear("proxy")

    def ensure_network(self) -> None:
        if docker("network", "inspect", self.cfg.network).returncode != 0:
            docker("network", "create", "--driver", "bridge", self.cfg.network, check=True)

    # ------------------------------------------------------------- launch (background)
    def _seed_lock(self, key: str) -> threading.Lock:
        with self.seed_locks_guard:
            return self.seed_locks.setdefault(key, threading.Lock())

    def seed_cache(self, target_mount: str, profile_id: str) -> None:
        """Copy the admin's trusted pre-warmed Gradle home for this profile into a NEW project cache.

        Seeds are produced by scripts/prewarm_gradle_cache.sh (pinned template only, no agent).
        Every project still gets its own writable copy; nothing writable is shared. Runs in a background
        launch, never in the scheduling loop. The copy goes to a temporary directory that is moved into
        place only when complete, so a failed or interrupted seed never leaves a half cache."""
        if not PROFILE_RE.match(profile_id or ""):
            return
        seed_vol = f"ms-gradle-seed-{profile_id}"
        seed_dir = self.cfg.data_dir / "shared" / "gradle-seed" / profile_id
        if docker("volume", "inspect", seed_vol).returncode == 0:
            src = f"{seed_vol}:/from:ro"
        elif seed_dir.is_dir():
            src = f"{seed_dir}:/from:ro"
        else:
            return
        script = ("set -e; T=/cache/gradle/.seed-tmp; rm -rf \"$T\"; mkdir \"$T\"; "
                  "if cp -a /from/. \"$T\"/; then cd \"$T\"; for x in * .[!.]* ..?*; do [ -e \"$x\" ] && mv \"$x\" ../; done; "
                  "cd /; rmdir \"$T\"; else rm -rf \"$T\"; exit 1; fi")
        with self._seed_lock(target_mount.split(":")[0]):
            try:
                cp = docker("run", "--rm", "--network", "none", "--user", f"{self.cfg.uid}:{self.cfg.gid}", "--cap-drop", "ALL",
                            "-v", src, "-v", target_mount, "--entrypoint", "sh", self.cfg.image, "-c", script, timeout=1800)
                ok, why = cp.returncode == 0, cp.stderr[-200:]
            except subprocess.TimeoutExpired:
                ok, why = False, "timeout after 1800s"
        log(f"seeded gradle cache from {src.split(':')[0]} ({'ok' if ok else 'failed, project builds without the seed: ' + why})")

    def mounts(self, pid: str, tid: str, profile_id: str = "") -> list[str]:
        d = self.cfg.data_dir
        proj = d / "projects" / pid
        task = d / "tasks" / tid
        for sub in ("workspace", "claude", "home") + (() if self.cfg.cache_volumes else ("gradle", "mcp-cache")):
            (proj / sub).mkdir(parents=True, exist_ok=True)
        (task / "in").mkdir(parents=True, exist_ok=True)
        (task / "out").mkdir(parents=True, exist_ok=True)
        if self.cfg.cache_volumes:
            # One named volume per project and cache (never shared between projects); faster than
            # bind mounts on Docker Desktop. The host/web never read these caches.
            caches = []
            for sub, dst in (("gradle", "/cache/gradle"), ("mcp", "/cache/mcp")):
                vol = f"ms-{sub}-{pid}"
                if docker("volume", "inspect", vol).returncode != 0:
                    docker("volume", "create", "--label", f"modstudio.project={pid}", vol, check=True)
                    if sub == "gradle":
                        # mounted at /cache/gradle so Docker initialises the empty volume agent-owned
                        self.seed_cache(f"{vol}:/cache/gradle", profile_id)
                caches.append(f"{vol}:{dst}:rw")
        else:
            gradle_dir = proj / "gradle"
            if not any(gradle_dir.iterdir()):
                self.seed_cache(f"{gradle_dir}:/cache/gradle", profile_id)
            caches = [f"{gradle_dir}:/cache/gradle:rw", f"{proj / 'mcp-cache'}:/cache/mcp:rw"]
        m = [
            f"{proj / 'workspace'}:/workspace:rw", f"{proj / 'claude'}:/state/claude:rw", f"{proj / 'home'}:/home/agent:rw",
            *caches,
            f"{task / 'in'}:/task/in:ro", f"{task / 'out'}:/task/out:rw",
        ]
        ro = d / "shared" / "gradle-ro"
        if ro.is_dir():
            m.append(f"{ro}:/cache/gradle-ro:ro")
        return m

    def _existing_container(self, name: str, tid: str) -> str | None:
        """A container of that name already started for this task (e.g. docker run succeeded but its reply
        was lost): its id, so it is adopted instead of being started twice. None if absent."""
        cp = docker("inspect", "--format", "{{.Id}} {{index .Config.Labels \"" + LABEL + "\"}}", name, timeout=30)
        if cp.returncode != 0:
            return None
        parts = cp.stdout.split()
        return parts[0] if len(parts) == 2 and parts[1] == tid else None

    def _launch_worker(self, p: PendingLaunch, env: dict) -> None:
        spec = p.spec
        tid, pid = spec["task_id"], spec["project_id"]
        try:
            existing = self._existing_container(p.name, tid)
            if existing:
                p.result = ("ok", existing)
                return
            fd, env_path = tempfile.mkstemp(prefix="ms-env-", text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    for k, v in env.items():
                        f.write(f"{k}={v}\n")
                os.chmod(env_path, 0o600)
                args = ["run", "-d", "--name", p.name, "--label", f"{LABEL}={tid}", "--label", f"modstudio.project={pid}",
                        "--label", f"modstudio.supervisor={self.id}", "--label", f"{RUN_LABEL}={p.run_id}",
                        "--user", f"{self.cfg.uid}:{self.cfg.gid}", "--read-only", "--cap-drop", "ALL",
                        "--security-opt", "no-new-privileges:true", "--pids-limit", str(self.cfg.pids),
                        "--memory", self.cfg.memory, "--memory-swap", self.cfg.memory, "--cpus", str(self.cfg.cpus),
                        "--shm-size", self.cfg.shm, "--tmpfs", f"/tmp:rw,exec,nosuid,size={self.cfg.tmp_size},mode=1777",
                        "--network", self.cfg.network, "--env-file", env_path]
                for m in self.mounts(pid, tid, spec.get("profile_id", "")):
                    args += ["-v", m]
                args += [self.cfg.image, "task"]
                try:
                    cp = docker(*args, timeout=180)
                except subprocess.TimeoutExpired:
                    existing = self._existing_container(p.name, tid)  # docker may have created it before timing out
                    p.result = ("ok", existing) if existing else ("infra", "docker run timed out after 180s")
                    return
            finally:
                try:
                    os.unlink(env_path)
                except OSError:
                    pass
            if cp.returncode == 0:
                p.result = ("ok", cp.stdout.strip()[:64])
            elif NAME_IN_USE.search(cp.stderr or "") and (existing := self._existing_container(p.name, tid)):
                p.result = ("ok", existing)
            else:
                # Task data cannot make docker run fail (image, limits and mounts are ours): this is Docker / host.
                p.result = ("infra", f"docker run exit {cp.returncode}: {cp.stderr.strip()[:400]}")
        except Exception as exc:  # mounts/seed/volume errors: host side as well
            p.result = ("infra", f"{type(exc).__name__}: {exc}")

    def start_launch(self, spec: dict) -> None:
        """Validate the claim and start it in the background; the loop keeps running meanwhile."""
        tid, pid = str(spec.get("task_id", "")), str(spec.get("project_id", ""))
        if not (HEX.match(tid) and HEX.match(pid)):
            raise ValueError("malformed ids from control program")
        self.cfg.reload()  # pick up .env changes for every new task container (in the loop: no races)
        env, pc = task_container_env(self.cfg.env)
        if pc.errors:
            log(f"provider config error for task {tid[:8]}: {pc.errors}")
        if self.cfg.provider_proxy:
            # The container only ever sees a token for this task, valid until shortly after its deadline.
            token = proxytoken.mint(self.cfg.proxy_key, tid, float(spec["deadline"]) + 600)
            base = f"http://{self.cfg.proxy_host}:8080"
            env.pop("ANTHROPIC_API_KEY", None)
            env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"] = f"{base}/anthropic", token
            if "IMAGE_API_BASE_URL" in env:
                env["IMAGE_API_BASE_URL"], env["IMAGE_API_KEY"] = f"{base}/image", token
        run_id = f"{int(spec.get('attempt', 1))}-{secrets.token_hex(4)}"
        env.update({
            "MODSTUDIO_DEADLINE": str(spec["deadline"]), "MODSTUDIO_DESKTOP": self.cfg.desktop, "DISPLAY": ":99",
            "MODSTUDIO_SESSION_RETENTION_DAYS": self.cfg.session_retention, "MODSTUDIO_RUN_ID": run_id,
            "CLAUDE_CONFIG_DIR": "/state/claude", "CLAUDE_CODE_PROJECT_DIR_NAME": "workspace", "HOME": "/home/agent",
            "GRADLE_USER_HOME": "/cache/gradle",
        })
        p = PendingLaunch(spec, run_id, f"ms-task-{tid[:12]}-{spec.get('attempt', 1)}")
        p.thread = threading.Thread(target=self._launch_worker, args=(p, env), name=f"launch-{tid[:8]}", daemon=True)
        self.pending[tid] = p
        p.thread.start()

    def collect_launches(self) -> None:
        for tid, p in list(self.pending.items()):
            if p.thread is not None and p.thread.is_alive():
                continue
            self.pending.pop(tid, None)
            kind, detail = p.result or ("infra", "launch thread ended without a result")
            if kind == "ok":
                t = Tracked(tid, p.name, p.spec["project_id"], p.spec["deadline"], p.run_id)
                t.container_id = str(detail)[:64]
                self.tracked[tid] = t
                self.start_backoff = 0.0
                log(f"started {p.name} for task {tid[:8]} project {p.spec['project_id'][:8]} run {p.run_id}"
                    f" ({time.time() - p.started:.0f}s)")
                self.ack_started(t)
            else:
                self.pause_claims(detail)
                self.to_release[tid] = detail[:60]
                log(f"could not start task {tid[:8]}: {detail}; returning it to the queue")
        self.release_pending()

    def ack_started(self, t: Tracked) -> None:
        """Tell the web the container runs. Idempotent; retried every loop until acknowledged. A lost reply
        never ends the task: the web state is re-read on the next heartbeat."""
        if t.started_acked:
            return
        try:
            res = self.api.call("POST", f"/internal/tasks/{t.task_id}/started",
                                {"container_id": t.container_id or t.container, "container_name": t.container, "run_id": t.run_id})
        except Exception as exc:
            self.rlog(f"started:{t.task_id}", f"started notification for {t.task_id[:8]} failed, will retry: {exc}")
            return
        self.rlog.clear(f"started:{t.task_id}")
        t.started_acked = True
        state = res.get("state")
        if state and state not in RUNNING_STATES:  # e.g. finished while the reply to an earlier attempt was lost
            self.stop_container(t, f"task already {state} on the web")

    def release_pending(self) -> None:
        for tid, reason in list(self.to_release.items()):
            try:
                res = self.api.call("POST", f"/internal/tasks/{tid}/release", {"supervisor_id": self.id, "reason": reason})
            except Exception as exc:
                self.rlog(f"release:{tid}", f"release of {tid[:8]} failed, will retry: {exc}")
                continue
            self.to_release.pop(tid, None)
            log(f"task {tid[:8]} released: web state {res.get('state')}")

    def pause_claims(self, why: str) -> None:
        self.start_backoff = min(START_PAUSE_MAX_S, max(START_PAUSE_MIN_S, self.start_backoff * 2 or START_PAUSE_MIN_S))
        self.claim_paused_until = time.time() + self.start_backoff
        log(f"pausing new tasks for {self.start_backoff:.0f}s (container start failed: {why[:200]})")

    def docker_healthy(self) -> bool:
        try:
            return docker_query("version", "--format", "{{.Server.Version}}", timeout=20).returncode == 0
        except DockerError:
            return False

    # ------------------------------------------------------------- events
    def _invalid_line(self, t: Tracked, line: bytes, why: str) -> None:
        t.invalid_lines += 1
        self.progress["invalid_event_lines"] += 1
        if t.invalid_lines <= 3 or t.invalid_lines % 100 == 0:
            log(f"task {t.task_id[:8]}: skipped invalid event line #{t.invalid_lines} ({why}; {len(line)} bytes: {line[:60]!r})")

    def _parse_event(self, t: Tracked, line: bytes) -> dict | None:
        """One complete line -> a valid event dict, or None (recorded and skipped)."""
        try:
            ev = json.loads(line)  # invalid UTF-8 raises UnicodeDecodeError, a ValueError like JSONDecodeError
        except (ValueError, RecursionError):
            self._invalid_line(t, line, "not JSON")
            return None
        if not isinstance(ev, dict):
            self._invalid_line(t, line, f"top level is {type(ev).__name__}")
            return None
        seq = ev.get("seq")
        if type(seq) is not int or seq <= 0 or not isinstance(ev.get("type"), str):
            self._invalid_line(t, line, "missing or invalid seq/type")
            return None
        if "data" in ev and not isinstance(ev["data"], dict):
            ev = {**ev, "data": {}}
        return ev

    def _find_newline(self, path: Path, start: int) -> int | None:
        with open(path, "rb") as fh:
            fh.seek(start)
            pos = start
            while True:
                block = fh.read(1024 * 1024)
                if not block:
                    return None
                i = block.find(b"\n")
                if i >= 0:
                    return pos + i
                pos += len(block)

    def forward_events(self, t: Tracked, final: bool = False) -> bool:
        """Deliver complete, valid new events of one task; returns True when the file is fully examined.

        offset = bytes examined (delivered or skipped); it only moves past a line once that line's event was
        acknowledged by the web (or the line was invalid). sent_seq = highest seq the web acknowledged.
        - an invalid complete line is logged (rate-limited) and skipped, so it can never block the file;
        - a line longer than one read window is skipped as invalid;
        - the unterminated last line is left for later while the runner may still be writing it; once the
          container has exited (final=True) it is recorded as truncated and skipped, never guessed at.
        After a supervisor restart offset starts at 0 and sent_seq at the web's cursor: re-reading is
        idempotent (seq filter here, (task, seq) uniqueness on the web)."""
        f = self.cfg.data_dir / "tasks" / t.task_id / "out" / "events.jsonl"
        if not f.exists():
            return True
        size = f.stat().st_size
        if t.offset > size:
            t.offset = 0  # replaced or truncated file: re-read, the seq filter prevents duplicates
        if t.offset >= size:
            return True
        with open(f, "rb") as fh:
            fh.seek(t.offset)
            chunk = fh.read(EVENT_READ_BYTES)
        items: list[tuple[int, dict | None]] = []
        start = 0
        while (nl := chunk.find(b"\n", start)) >= 0:
            items.append((t.offset + nl + 1, self._parse_event(t, chunk[start:nl])))
            start = nl + 1
        scan_end = t.offset + start
        if start < len(chunk):
            if start == 0 and len(chunk) == EVENT_READ_BYTES:
                nl_at = self._find_newline(f, t.offset + len(chunk))
                if nl_at is not None:
                    self._invalid_line(t, chunk[:60], f"line longer than {EVENT_READ_BYTES} bytes")
                    items.append((nl_at + 1, None))
                    scan_end = nl_at + 1
                elif final:
                    self._invalid_line(t, chunk[:60], "oversized unterminated tail")
                    scan_end = size
            elif final and t.offset + len(chunk) >= size:
                if not t.truncated_tail:
                    t.truncated_tail = True
                    log(f"task {t.task_id[:8]}: last event line was cut off ({size - scan_end} bytes, e.g. SIGKILL); skipped")
                scan_end = size
        batch: list[dict] = []
        batch_end = t.offset
        for end, ev in items:
            if ev is not None and ev["seq"] > t.sent_seq:
                batch.append(ev)
            batch_end = end
            if len(batch) >= EVENT_BATCH:
                self._post_events(t, batch, batch_end)
                batch = []
        if batch:
            self._post_events(t, batch, batch_end)
        t.offset = max(t.offset, scan_end)
        return t.offset >= size

    def _post_events(self, t: Tracked, batch: list[dict], end_offset: int) -> None:
        self.api.call("POST", f"/internal/tasks/{t.task_id}/events", {"events": batch}, timeout=120)
        t.sent_seq = max(t.sent_seq, max(e["seq"] for e in batch))
        t.offset = max(t.offset, end_offset)
        self.progress["events_forwarded"] += len(batch)

    # ------------------------------------------------------------- lifecycle
    def stop_container(self, t: Tracked, reason: str) -> None:
        if t.kill_reason:
            return
        t.kill_reason = reason
        t.kill_at = time.time()
        log(f"stopping {t.container} ({reason})")
        try:
            docker("kill", "--signal", "TERM", t.container, timeout=30)
        except subprocess.TimeoutExpired:
            log(f"docker kill TERM {t.container} timed out; retrying as SIGKILL after the grace period")

    def finalize(self, t: Tracked) -> None:
        """Container exited or vanished: drain its events, report, then remove it. Every step is retried on
        the next loop if it fails, and repeating it is harmless (seq / dedupe keys on the web)."""
        try:
            st = self.container_state(t.container)
        except DockerError as exc:
            self.rlog(f"inspect:{t.task_id}", f"cannot inspect {t.container}, keeping the task: {exc}")
            return
        self.rlog.clear(f"inspect:{t.task_id}")
        if st is not None and st["Status"] in ("running", "paused", "restarting"):
            return  # still alive: the container list was momentarily inconsistent
        if st is not None and st["Status"] == "created" and time.time() - t.created < 60:
            return
        exit_code = st.get("ExitCode") if st is not None and st["Status"] in ("exited", "dead") else None
        exit_code = exit_code if type(exit_code) is int else None
        oom = bool(st and st.get("OOMKilled"))
        budget = time.monotonic() + FINAL_DRAIN_BUDGET_S
        try:
            while not self.forward_events(t, final=True):
                if time.monotonic() > budget:
                    log(f"final event drain of {t.task_id[:8]} continues next loop (offset {t.offset})")
                    return
        except Exception as exc:
            self.rlog(f"drain:{t.task_id}", f"final event flush failed {t.task_id[:8]}, will retry: {exc}")
            return  # container kept until its events are delivered
        reason = t.kill_reason or ("oom" if oom else ("exited" if st is not None else "container_missing"))
        try:
            res = self.api.call("POST", f"/internal/tasks/{t.task_id}/finished",
                                {"exit_code": exit_code, "reason": reason[:64], "run_id": t.run_id})
        except Exception as exc:
            self.rlog(f"finished:{t.task_id}", f"finished report for {t.task_id[:8]} failed, will retry: {exc}")
            return
        try:
            rm = docker("rm", "-f", t.container, timeout=60)  # removes every process of the task
            if rm.returncode != 0 and not NO_SUCH.search(rm.stderr or ""):
                log(f"docker rm {t.container} failed ({rm.stderr.strip()[:200]}); the orphan sweep will retry")
        except subprocess.TimeoutExpired:
            log(f"docker rm {t.container} timed out; the orphan sweep will retry")
        self.tracked.pop(t.task_id, None)
        log(f"finished {t.container} exit={exit_code} oom={oom} reason={reason} web={res.get('state')}"
            + (f" invalid_lines={t.invalid_lines}" if t.invalid_lines else "") + (" truncated_tail" if t.truncated_tail else ""))

    def heartbeat(self, containers: dict | None) -> dict:
        try:
            docker_version = docker("version", "--format", "{{.Server.Version}}", timeout=20).stdout.strip()
        except subprocess.TimeoutExpired:
            docker_version = ""
        info = {"pid": os.getpid(), "image": self.cfg.image, "image_id": self.image_id, "data_dir": str(self.cfg.data_dir),
                "seed_manifest": self.seed_manifest, "docker": docker_version, "slots": self.cfg.local_slots,
                "credential_proxy": {"enabled": self.cfg.provider_proxy, "ok": self.proxy_ok, "detail": self.proxy_detail},
                "progress": {**self.progress, "docker_ok": self.docker_ok, "claims_paused_until": self.claim_paused_until,
                             "tracked": len(self.tracked), "pending_launches": len(self.pending)}}
        return self.api.call("POST", "/internal/supervisor/heartbeat", {
            "supervisor_id": self.id, "info": info,
            "containers": [{"task_id": tid, "name": c["name"], "state": c["state"]} for tid, c in (containers or {}).items()]})

    def reconcile(self, hb: dict, containers: dict | None) -> None:
        now = time.time()
        tasks = [x for x in hb.get("tasks", []) if isinstance(x, dict) and HEX.match(str(x.get("id", "")))]
        self.active_ids = {x["id"] for x in tasks}
        for task in tasks:
            tid = task["id"]
            if tid in self.tracked:
                t = self.tracked[tid]
                t.sent_seq = max(t.sent_seq, int(task.get("event_cursor") or 0))
                t.inactive_since = None
                if task.get("cancel_requested") and t.cancel_at is None:
                    t.cancel_at = now
                    cancel = self.cfg.data_dir / "tasks" / tid / "in" / "cancel"
                    try:
                        cancel.write_text("cancel requested\n")
                    except OSError as exc:
                        log(f"cannot write cancel file for {tid[:8]}: {exc}")
                    log(f"cancel requested for {tid[:8]}; grace {CANCEL_GRACE_S}s")
                continue
            if tid in self.pending or tid in self.to_release:
                continue
            if containers is None:
                continue  # Docker state unknown: never adopt or declare lost on missing data
            if tid in containers:  # adopt after supervisor restart
                c = containers[tid]
                t = Tracked(tid, c["name"], c["project"], task.get("deadline"), c.get("run_id"))
                t.container_id = str(c.get("id") or "")
                t.sent_seq = int(task.get("event_cursor") or 0)
                t.started_acked = task.get("state") != "dispatched"
                self.tracked[tid] = t
                log(f"adopted existing container {c['name']} (cursor {t.sent_seq}, run {t.run_id})")
                self.ack_started(t)
            elif now - self.recent_claims.get(tid, 0) > LOST_GRACE_S:
                # Assigned to us, but not in our container list. Confirm with inspect before giving up on it.
                name = task.get("container_name")
                if name:
                    try:
                        if self.container_state(name) is not None:
                            continue
                    except DockerError as exc:
                        self.rlog(f"lost:{tid}", f"cannot confirm container of {tid[:8]}: {exc}")
                        continue
                log(f"task {tid[:8]} has no container; reporting lost")
                try:
                    self.api.call("POST", f"/internal/tasks/{tid}/finished", {"exit_code": None, "reason": "container_lost"})
                except Exception as exc:
                    self.rlog(f"lostreport:{tid}", f"lost report for {tid[:8]} failed: {exc}")
        for t in list(self.tracked.values()):
            # The web no longer lists the task as running for us (finished, interrupted by an admin, ...):
            # stop the container instead of letting it run unmanaged until its deadline.
            if t.task_id in self.active_ids or not t.started_acked:
                continue
            t.inactive_since = t.inactive_since or now
            if now - t.inactive_since > INACTIVE_GRACE_S:
                self.stop_container(t, "inactive_on_web")

    def enforce_limits(self) -> None:
        """Cancel grace, deadlines and SIGKILL escalation: local decisions that need neither the web nor
        the container list."""
        now = time.time()
        for t in list(self.tracked.values()):
            if t.cancel_at and now - t.cancel_at > CANCEL_GRACE_S:
                self.stop_container(t, "cancelled")
            if t.deadline and now > float(t.deadline):
                self.stop_container(t, "timeout")
            if t.kill_at and now - t.kill_at > KILL_GRACE_S:
                try:
                    docker("kill", t.container, timeout=30)  # SIGKILL whatever ignored SIGTERM
                except subprocess.TimeoutExpired:
                    pass

    def sweep_orphans(self, containers: dict) -> None:
        for tid, c in containers.items():
            # A labelled container whose task is not active for this supervisor must not keep writing.
            if (tid in self.tracked or tid in self.pending or tid in self.active_ids
                    or time.time() - self.recent_claims.get(tid, 0) < LOST_GRACE_S):
                continue
            try:
                if c["state"] == "running":
                    log(f"orphan container {c['name']} for inactive task {tid[:8]}: stopping")
                    docker("kill", c["name"], timeout=30)
                docker("rm", "-f", c["name"], timeout=60)
            except subprocess.TimeoutExpired:
                self.rlog(f"orphan:{tid}", f"removing orphan {c['name']} timed out; will retry")

    def can_claim(self) -> bool:
        if self.stopping or not self.docker_ok or not self.image_id or not self.proxy_ok:
            return False
        if len(self.tracked) + len(self.pending) + len(self.to_release) >= self.cfg.local_slots:
            return False
        if time.time() < self.claim_paused_until:
            return False
        if self.start_backoff and not self.docker_healthy():  # after a start failure: probe before claiming again
            self.pause_claims("docker still unavailable")
            return False
        return True

    def tick(self) -> None:
        try:
            containers: dict | None = self.list_containers()
            if not self.docker_ok:
                log("docker answers again; resuming container checks")
            self.docker_ok = True
        except DockerError as exc:
            containers = None
            self.docker_ok = False
            self.rlog("docker", f"docker state unknown, not finalizing or removing anything: {exc}")
        self.collect_launches()
        if time.time() - self.last_hb > 5:
            try:
                hb = self.heartbeat(containers)
            except Exception as exc:  # web unreachable: local limits, event retries and finalize retries go on
                hb = None
                self.rlog("web", f"heartbeat failed: {type(exc).__name__}: {exc}")
            if hb is not None:
                self.rlog.clear("web")
                self.last_hb = time.time()
                self.reconcile(hb, containers)
        self.enforce_limits()
        for t in list(self.tracked.values()):
            try:
                self.ack_started(t)
                self.forward_events(t)
                self.rlog.clear(f"forward:{t.task_id}")
            except Exception as exc:  # one task's problem never stops the others
                self.progress["last_error"] = f"{t.task_id[:8]}: {type(exc).__name__}: {exc}"[:300]
                self.rlog(f"forward:{t.task_id}", f"event forward failed {t.task_id[:8]}: {type(exc).__name__}: {exc}")
            if containers is None:
                continue
            c = containers.get(t.task_id)
            if c is None or c["state"] in ("exited", "dead", "created"):
                if c is None and time.time() - t.created < 10:
                    continue
                try:
                    self.finalize(t)
                except Exception as exc:
                    self.rlog(f"finalize:{t.task_id}", f"finalize {t.task_id[:8]} failed, will retry: {type(exc).__name__}: {exc}")
        if containers is not None:
            self.sweep_orphans(containers)
        if self.can_claim():
            res = self.api.call("POST", "/internal/supervisor/claim", {"supervisor_id": self.id})
            spec = res.get("task")
            if spec:
                self.recent_claims[str(spec.get("task_id"))] = time.time()
                try:
                    self.start_launch(spec)
                except Exception as exc:  # malformed claim: this task's input, not the host
                    log(f"cannot start claimed task: {exc}")
                    try:
                        self.api.call("POST", f"/internal/tasks/{spec.get('task_id')}/finished",
                                      {"exit_code": None, "reason": "task_input_error"})
                    except Exception as exc2:
                        log(f"reporting the bad claim failed: {exc2}")
        self.progress["tick_at"] = time.time()

    def run(self, once: bool = False) -> None:
        log(f"supervisor {self.id} data={self.cfg.data_dir} image={self.cfg.image} url={self.cfg.url}")
        if os.name == "posix":
            st = self.cfg.data_dir.stat()
            if str(st.st_uid) != self.cfg.uid:
                log(f"WARNING: data dir owner uid {st.st_uid} != MODSTUDIO_AGENT_UID {self.cfg.uid}; task containers may not be able to write")
        last_image_check = 0.0
        while True:
            if time.time() - last_image_check > (300 if self.image_id and self.proxy_ok else 30):
                try:
                    self.ensure_network()
                    self.refresh_image_info()
                    self.check_proxy()
                except Exception as exc:  # docker temporarily unavailable: keep running, retry
                    log(f"docker/image check failed: {type(exc).__name__}: {exc}")
                last_image_check = time.time()
            try:
                self.tick()
            except urllib.error.URLError as exc:
                self.rlog("web", f"control program unreachable: {exc}")
            except Exception as exc:
                self.progress["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                self.rlog("tick", f"tick error: {type(exc).__name__}: {exc}")
            if once:
                return
            if self.stopping and not self.tracked and not self.pending:
                return
            time.sleep(2)


RUNNING_STATES = ("dispatched", "running", "initializing", "starting_desktop", "building", "repairing",
                  "validating", "starting_game", "testing", "cancelling")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default=str(ROOT / ".env"))
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    sup = Supervisor(Config(Path(a.env_file)))

    def stop(*_):
        # Stop claiming; running task containers keep going and are re-adopted on restart.
        log("stop requested: no new tasks will be claimed; exiting")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    sup.run(once=a.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
