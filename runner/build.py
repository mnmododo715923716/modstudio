"""Final verification build with the profile's fixed command and artifact rules."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from msshared import jarcheck
from msshared import resources as rescheck
from .project_init import git, read_properties

JDK_ROOT = Path("/opt/jdk")
JDK_VERSIONS = ("8", "17", "21", "25")
NETWORK_ERRORS = re.compile(r"(SSLHandshakeException|SSL peer shut down|Connection reset|Connect timed out|Read timed out|UnknownHostException|Could not GET 'https?://|Could not HEAD 'https?://|503 Service Unavailable|502 Bad Gateway)")
# Failures of the build environment, not of the project's code: never handed to the agent as a repair task.
ENVIRONMENT_ERRORS = re.compile(r"(Read-only file system|No space left on device|Disk quota exceeded|Too many open files|OutOfMemoryError: unable to create native thread)")
RO_CACHE_MOUNT = "/cache/gradle-ro"
REQUIRED_TASKS = {"forge": [":reobfJar"], "neoforge": [":jar"], "fabric": [":remapJar"]}
TASK_LINE = re.compile(r"^> Task (:[\w:-]+)(?:\s+(UP-TO-DATE|NO-SOURCE|SKIPPED|FROM-CACHE|FAILED))?\s*$", re.M)


@dataclass
class BuildResult:
    attempt: int
    ok: bool
    exit_code: int | None
    duration_s: float
    log_path: str
    commit: str
    tree: str
    jdk: int
    command: list[str]
    error_summary: str = ""
    failure: str = ""  # gradle | environment | timeout | cancelled | no_artifact | ambiguous_artifact | validation
    jar: str | None = None
    jar_name: str | None = None
    inspection: dict = field(default_factory=dict)
    source_resources: dict = field(default_factory=dict)
    tasks_run: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    expected_version: str | None = None
    network_retries: int = 0  # automatic re-runs after a dependency-download/TLS error (not repair rounds)
    tries: list[dict] = field(default_factory=list)  # per Gradle run: exit code, failure, network error, log offset

    def as_event(self) -> dict:
        d = dict(self.__dict__)
        d["inspection"] = {k: v for k, v in self.inspection.items() if k != "resources"}
        d["resource_report"] = (self.inspection.get("resources") or {})
        return d


def snapshot(workspace: Path, message: str) -> tuple[str, str]:
    """Commit the current source state; returns (commit, tree)."""
    git(workspace, "add", "-A")
    if git(workspace, "status", "--porcelain").stdout.strip():
        git(workspace, "commit", "-q", "-m", message)
    commit = git(workspace, "rev-parse", "HEAD").stdout.strip()
    tree = git(workspace, "rev-parse", "HEAD^{tree}").stdout.strip()
    return commit, tree


def build_env(jdk: int, use_ro_cache: bool = False) -> dict:
    java_home = str(JDK_ROOT / str(jdk))
    paths = ",".join(str(JDK_ROOT / v) for v in JDK_VERSIONS)
    env = {
        "HOME": os.environ.get("HOME", "/home/agent"),
        "PATH": f"{java_home}/bin:/usr/local/bin:/usr/bin:/bin",
        "JAVA_HOME": java_home,
        "GRADLE_USER_HOME": os.environ.get("GRADLE_USER_HOME", "/cache/gradle"),
        "GRADLE_OPTS": f"-Dorg.gradle.java.installations.auto-download=false -Dorg.gradle.java.installations.auto-detect=false -Dorg.gradle.java.installations.paths={paths} -Dorg.gradle.internal.repository.max.retries=8 -Dorg.gradle.internal.repository.initial.backoff=2000 -Dorg.gradle.internal.http.connectionTimeout=60000 -Dorg.gradle.internal.http.socketTimeout=120000 -Duser.home={os.environ.get('HOME', '/home/agent')}",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
    }
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    # Optional admin pre-warmed read-only dependency cache, per profile: Fabric Loom writes
    # *.loom-target.att files next to cached jars and fails on a read-only cache.
    if use_ro_cache and Path(RO_CACHE_MOUNT, "modules-2").is_dir():
        env["GRADLE_RO_DEP_CACHE"] = RO_CACHE_MOUNT
    return env


def build_command(profile: dict) -> list[str]:
    paths = ",".join(str(JDK_ROOT / v) for v in JDK_VERSIONS)
    return ["./gradlew", *profile["gradle"]["tasks"], *profile["gradle"]["args"],
            "-Porg.gradle.java.installations.auto-download=false",
            "-Porg.gradle.java.installations.auto-detect=false",
            f"-Porg.gradle.java.installations.paths={paths}"]


def summarize_errors(log: str, limit: int = 6000) -> str:
    lines = log.splitlines()
    keep: list[str] = []
    for i, line in enumerate(lines):
        if re.search(r"(error:|\berror\b.*\.java:\d+|FAILURE:|What went wrong|Could not|Exception|BUILD FAILED|warning: \[removal\])", line):
            keep.extend(lines[max(0, i - 1): i + 6])
    text = "\n".join(dict.fromkeys(keep)) if keep else "\n".join(lines[-80:])
    return text[-limit:]


def select_artifact(workspace: Path, profile: dict, started: float) -> tuple[Path | None, str, list[str]]:
    art = profile["artifact"]
    d = workspace / art["dir"]
    excl = re.compile(r"-(%s)\.jar$" % "|".join(map(re.escape, art["exclude_classifiers"])))
    if not d.is_dir():
        return None, "no_artifact", []
    all_jars = sorted(p for p in d.glob("*.jar") if p.is_file() and not p.is_symlink())
    candidates = [p for p in all_jars if not excl.search(p.name)]
    fresh = [p for p in candidates if p.stat().st_mtime >= started - 2]
    stale = [p.name for p in candidates if p not in fresh]
    if not fresh:
        return None, "no_artifact", [p.name for p in all_jars]
    if len(fresh) > 1:
        return None, "ambiguous_artifact", [p.name for p in fresh]
    return fresh[0], "", stale


def _gradle(cmd, workspace: Path, jdk: int, log_path: Path, commit: str, started: float, timeout_s: float,
            should_cancel, append: bool = False, use_ro_cache: bool = False) -> tuple[int | None, str]:
    """Run gradle in its own process group; returns (returncode, failure) with failure in ''|timeout|cancelled."""
    failure = ""
    with open(log_path, "ab" if append else "wb") as log:
        head = "# --- retry after network error ---\n" if append else ""
        log.write(f"{head}$ {' '.join(cmd)}\n# JAVA_HOME=/opt/jdk/{jdk} commit={commit}\n".encode())
        log.flush()
        proc = subprocess.Popen(cmd, cwd=workspace, env=build_env(jdk, use_ro_cache), stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        while True:
            try:
                proc.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                if time.time() - started > timeout_s or should_cancel():
                    failure = "timeout" if time.time() - started > timeout_s else "cancelled"
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(proc.pid, sig)
                        except ProcessLookupError:
                            break
                        try:
                            proc.wait(timeout=10)
                            break
                        except subprocess.TimeoutExpired:
                            pass
                    break
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # gradle workers left in the group
    except (ProcessLookupError, PermissionError):
        pass
    return proc.returncode, failure


def classify_failure(text: str) -> tuple[str, str]:
    """Failure class of ONE Gradle run from that run's own log: ("environment", cause) for host/network
    problems the agent cannot fix, else ("gradle", "") so the normal repair flow handles it."""
    env_err = ENVIRONMENT_ERRORS.search(text[-200000:])
    if env_err:
        return "environment", env_err.group(1)
    if NETWORK_ERRORS.search(text[-20000:]):
        return "environment", "依赖下载/网络错误（重试后仍失败）"
    return "gradle", ""


def run_build(workspace: Path, profile: dict, mod_id: str, out_dir: Path, attempt: int, timeout_s: float,
              should_cancel=lambda: False) -> BuildResult:
    bdir = out_dir / "builds" / str(attempt)
    bdir.mkdir(parents=True, exist_ok=True)
    log_path = bdir / "build.log"
    commit, tree = snapshot(workspace, f"Mod Studio build attempt {attempt}")
    props_file = workspace / profile["properties"]["file"]
    expected_version = read_properties(props_file).get(profile["properties"]["version"]) if props_file.exists() else None
    jdk = int(profile["gradle"]["jdk"])
    cmd = build_command(profile)
    res = BuildResult(attempt, False, None, 0.0, str(log_path), commit, tree, jdk, cmd, expected_version=expected_version)
    gradlew = workspace / "gradlew"
    if not gradlew.is_file():
        res.failure, res.error_summary = "gradle", "项目缺少 gradlew（Gradle Wrapper）"
        return res
    gradlew.chmod(0o755)
    libs = workspace / profile["artifact"]["dir"]
    if libs.is_dir():
        shutil.rmtree(libs)  # never let a previous build's jar be picked
    started = time.time()
    # Every Gradle run is classified on ITS OWN part of build.log: build.log keeps all runs for diagnosis,
    # but a network error of an earlier run must not decide what the latest failure was (2026-11-06:
    # network error, then a real compile error, was reported as an environment fault and skipped repair).
    text = ""
    for net_try in (1, 2):
        offset = log_path.stat().st_size if net_try > 1 and log_path.exists() else 0
        rc, res.failure = _gradle(cmd, workspace, jdk, log_path, commit, started, timeout_s, should_cancel, append=net_try > 1,
                                  use_ro_cache=bool(profile["gradle"].get("ro_dep_cache", False)))
        with open(log_path, "rb") as f:
            f.seek(offset)
            text = f.read().decode("utf-8", "replace")
        network = bool(NETWORK_ERRORS.search(text[-20000:]))
        res.tries.append({"try": net_try, "exit_code": rc, "failure": res.failure, "network_error": network, "log_offset": offset})
        if rc != 0 and not res.failure and net_try == 1 and network:
            res.warnings.append("首次构建遇到网络错误（依赖下载/TLS），已自动重试一次（不计入修复轮数）")
            res.network_retries += 1
            continue
        break
    res.exit_code = rc
    res.duration_s = round(time.time() - started, 1)
    res.tasks_run = [m.group(1) for m in TASK_LINE.finditer(text) if m.group(2) not in ("SKIPPED", "NO-SOURCE")]
    if res.failure:
        res.error_summary = summarize_errors(text)
        return res
    if rc != 0:
        res.error_summary = summarize_errors(text)
        res.failure, cause = classify_failure(text)
        if res.failure == "environment":
            res.error_summary = f"构建环境故障（不是项目代码问题）：{cause}\n" + res.error_summary
        return res
    missing = [t for t in REQUIRED_TASKS.get(profile["loader"], []) if t not in res.tasks_run]
    if missing:
        res.failure = "validation"
        res.error_summary = f"构建通过但未执行 profile 要求的任务 {missing}：产物可能不是运行时 JAR"
        return res
    jar, why, extra = select_artifact(workspace, profile, started)
    if jar is None:
        res.failure = why
        res.error_summary = ("构建成功但没有找到本次构建生成的运行时 JAR" if why == "no_artifact"
                             else f"存在多个候选 JAR，无法确定交付物: {extra}")
        return res
    if extra:
        res.warnings.append(f"忽略非本次构建的旧文件: {extra}")
    dest = bdir / jar.name
    shutil.copy2(jar, dest)
    res.jar, res.jar_name = str(dest), jar.name
    res.inspection = jarcheck.inspect_jar(dest, profile, mod_id, expected_version)
    roots = [workspace / r for r in profile["resources"].get("source_roots", ["src/main/resources"])]
    res.source_resources = rescheck.validate(rescheck.entries_from_dirs(roots), mod_id=mod_id, profile=profile,
                                             declared_namespaces=[d["id"] for d in profile.get("dependencies", [])]).as_dict()
    if git(workspace, "rev-parse", "HEAD^{tree}").stdout.strip() != tree or git(workspace, "status", "--porcelain").stdout.strip():
        res.warnings.append("构建过程中源码目录发生变化；产物仍绑定到构建前快照 " + commit[:12])
    if not res.inspection.get("ok"):
        res.failure = "validation"
        res.error_summary = "JAR/资源校验失败:\n" + "\n".join(res.inspection.get("errors", [])[:30])
        return res
    res.ok = True
    return res
