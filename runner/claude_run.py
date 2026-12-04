"""Run Claude Code headless as a child process and stream its events.

Every invocation goes through build_argv(), which always includes
--dangerously-skip-permissions (first run, --resume, repair, test, restart).
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .claude_stream import StreamParser, classify

CLAUDE_BIN = os.environ.get("MODSTUDIO_CLAUDE_BIN", "/opt/modstudio/npm/bin/claude")


def build_argv(*, resume: str | None, include_partial: bool, extra: list[str] | None = None) -> list[str]:
    argv = [
        CLAUDE_BIN, "-p",
        "--dangerously-skip-permissions",
        "--output-format", "stream-json",
        "--verbose",
    ]
    if include_partial:
        argv.append("--include-partial-messages")
    if resume:
        argv += ["--resume", resume]
    argv += extra or []
    return argv


def claude_env(base: dict | None = None) -> dict:
    """Environment for Claude: launch-env-only switches are set here, not in settings.json."""
    env = dict(base or os.environ)
    env["CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
    env.setdefault("CLAUDE_CONFIG_DIR", "/state/claude")
    env.setdefault("CLAUDE_CODE_PROJECT_DIR_NAME", "workspace")
    env.pop("CLAUDECODE", None)  # never look like a nested session
    return env


@dataclass
class RunResult:
    outcome: str
    detail: str
    exit_code: int | None
    parser: StreamParser
    stderr_tail: str
    duration_s: float
    timed_out: bool
    cancelled: bool


def kill_group(proc: subprocess.Popen, grace: float = 8.0) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def run_claude(prompt: str, *, cwd: str, resume: str | None, timeout_s: float, on_event: Callable[[dict], None],
               include_partial: bool = False, should_cancel: Callable[[], bool] = lambda: False,
               env: dict | None = None, stderr_log: str | None = None, effort: str | None = None) -> RunResult:
    parser = StreamParser(include_partial=include_partial)
    argv = build_argv(resume=resume, include_partial=include_partial, extra=["--effort", effort] if effort else None)
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=claude_env(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as exc:
        return RunResult("spawn_error", f"无法启动 Claude: {exc}", None, parser, "", 0.0, False, False)

    stderr_chunks: list[str] = []
    # Reader failures are reported to the main loop, never swallowed: a dead reader would leave Claude
    # blocked on a full pipe until the phase timeout. After a failure the readers keep draining (and drop
    # the data) so the child can exit; memory stays bounded (stderr tail list, parser per line).
    reader_errors: list[str] = []
    dropped = [0]
    log_f = [None]
    if stderr_log:
        try:
            log_f[0] = open(stderr_log, "a", encoding="utf-8")
        except OSError as exc:
            stderr_chunks.append(f"[Mod Studio] stderr 日志不可写，只保留内存中的末尾部分：{exc}\n")

    def read_stdout():
        assert proc.stdout is not None
        try:
            for raw in iter(proc.stdout.readline, b""):
                if reader_errors:
                    dropped[0] += 1
                    continue
                try:
                    for ev in parser.feed(raw.decode("utf-8", "replace")):
                        on_event(ev)
                except Exception as exc:  # e.g. the event outbox could not be written (disk full, fsync error)
                    reader_errors.append(f"处理 Claude 输出失败：{type(exc).__name__}: {exc}")
            if not reader_errors:
                for ev in parser.flush():
                    on_event(ev)
        except Exception as exc:
            reader_errors.append(f"读取 Claude 输出失败：{type(exc).__name__}: {exc}")

    def read_stderr():
        assert proc.stderr is not None
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace")
                stderr_chunks.append(line)
                if len(stderr_chunks) > 400:
                    del stderr_chunks[:200]
                if log_f[0] is not None:
                    try:
                        log_f[0].write(line)
                        log_f[0].flush()
                    except (OSError, ValueError) as exc:
                        stderr_chunks.append(f"[Mod Studio] stderr 日志写入失败，已停止写文件：{exc}\n")
                        try:
                            log_f[0].close()
                        except OSError:
                            pass
                        log_f[0] = None
                if ("dangerous rm" in line or "EVEN_MORE_DANGEROUSLY" in line) and not reader_errors:
                    try:
                        on_event({"type": "agent_notice", "line": line.strip()[:400]})
                    except Exception as exc:
                        reader_errors.append(f"处理 Claude stderr 失败：{type(exc).__name__}: {exc}")
        except Exception as exc:
            reader_errors.append(f"读取 Claude stderr 失败：{type(exc).__name__}: {exc}")

    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_out.start()
    t_err.start()
    try:
        assert proc.stdin is not None
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        pass

    timed_out = cancelled = False
    while True:
        try:
            proc.wait(timeout=1.0)
            break
        except subprocess.TimeoutExpired:
            if reader_errors:
                kill_group(proc)
                break
            if time.monotonic() - start > timeout_s:
                timed_out = True
                kill_group(proc)
                break
            if should_cancel():
                cancelled = True
                kill_group(proc)
                break
    # The CLI may leave children (MCP servers, shells) in its process group.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    t_out.join(timeout=10)
    t_err.join(timeout=10)
    if log_f[0] is not None:
        try:
            log_f[0].close()
        except OSError:
            pass
    stderr_tail = "".join(stderr_chunks[-60:])
    if reader_errors:
        detail = reader_errors[0] + (f"（之后丢弃了 {dropped[0]} 行输出）" if dropped[0] else "") + "；已终止 Claude 进程组"
        return RunResult("runner_error", detail, proc.returncode, parser, stderr_tail, time.monotonic() - start, False, cancelled)
    outcome, detail = classify(proc.returncode, parser, stderr_tail, timed_out=timed_out, cancelled=cancelled)
    return RunResult(outcome, detail, proc.returncode, parser, stderr_tail, time.monotonic() - start, timed_out, cancelled)
