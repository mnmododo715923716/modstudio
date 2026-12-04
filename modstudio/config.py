"""Runtime configuration.

Two groups of variables, both read from the environment (.env via Compose for the web
container, the same .env file re-read by the supervisor at every task launch):

* Platform variables: MODSTUDIO_*, IMAGE_API_* — interpreted by Mod Studio.
* Claude Code official variables: ANTHROPIC_*, CLAUDE_CODE_*, ... — passed through to
  the task container unchanged (allowlist in PROVIDER_PASSTHROUGH).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Claude Code official variables forwarded to task containers (never to the browser).
PROVIDER_PASSTHROUGH = (
    "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_CUSTOM_HEADERS",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "CLAUDE_CODE_DISABLE_STRUCTURED_OUTPUTS", "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    "API_TIMEOUT_MS", "MAX_MCP_OUTPUT_TOKENS", "MCP_TIMEOUT", "BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
)
SECRET_KEYS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "IMAGE_API_KEY", "MODSTUDIO_SUPERVISOR_TOKEN", "MODSTUDIO_SECRET_KEY")


def _int(name: str, default: int, lo: int = 0, hi: int = 10**9) -> int:
    raw = os.environ.get(name, "")
    try:
        v = int(raw) if raw.strip() else default
    except ValueError:
        raise ConfigError(f"{name} 必须是整数，当前值无效")
    return max(lo, min(hi, v))


def _price(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        v = float(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} 必须是数字（美元 / 百万 token），当前值无效")
    if not 0 <= v <= 10000:
        raise ConfigError(f"{name} 超出范围 0–10000")
    return v


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


class ConfigError(ValueError):
    pass


@dataclass
class ProviderConfig:
    base_url: str
    auth_mode: str  # auth_token | api_key | none
    credential: str = field(repr=False, default="")
    model: str = ""
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def masked(self) -> dict:
        c = self.credential
        return {
            "base_url": self.base_url or "(默认 Anthropic)",
            "auth_mode": self.auth_mode,
            "credential": (c[:4] + "…" + c[-4:]) if len(c) > 12 else ("已设置" if c else "未设置"),
            "model": self.model or "(CLI 默认)",
            "errors": self.errors,
            "notes": self.notes,
        }


def provider_from_env(env: dict | None = None) -> ProviderConfig:
    """Resolve which single credential is used. AUTH_TOKEN → 'Authorization: Bearer', API_KEY → 'X-Api-Key'."""
    env = env if env is not None else os.environ
    token = env.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    key = env.get("ANTHROPIC_API_KEY", "").strip()
    mode = env.get("MODSTUDIO_PROVIDER_AUTH", "auto").strip().lower() or "auto"
    pc = ProviderConfig(base_url=env.get("ANTHROPIC_BASE_URL", "").strip(), auth_mode="none", model=env.get("ANTHROPIC_MODEL", "").strip())
    if mode not in ("auto", "auth_token", "api_key"):
        pc.errors.append("MODSTUDIO_PROVIDER_AUTH 只能是 auto、auth_token 或 api_key")
        return pc
    if mode == "auto":
        if token and key:
            pc.errors.append("ANTHROPIC_AUTH_TOKEN 与 ANTHROPIC_API_KEY 同时设置：两者对应不同认证头，请只保留供应商要求的一个，或设置 MODSTUDIO_PROVIDER_AUTH 明确选择")
        elif token:
            pc.auth_mode, pc.credential = "auth_token", token
        elif key:
            pc.auth_mode, pc.credential = "api_key", key
        else:
            pc.errors.append("未配置模型凭据：设置 ANTHROPIC_AUTH_TOKEN（Authorization: Bearer）或 ANTHROPIC_API_KEY（X-Api-Key）之一")
    elif mode == "auth_token":
        if not token:
            pc.errors.append("MODSTUDIO_PROVIDER_AUTH=auth_token 但 ANTHROPIC_AUTH_TOKEN 为空")
        pc.auth_mode, pc.credential = "auth_token", token
        if key:
            pc.notes.append("已按配置忽略 ANTHROPIC_API_KEY（不会传给任务容器）")
    else:
        if not key:
            pc.errors.append("MODSTUDIO_PROVIDER_AUTH=api_key 但 ANTHROPIC_API_KEY 为空")
        pc.auth_mode, pc.credential = "api_key", key
        if token:
            pc.notes.append("已按配置忽略 ANTHROPIC_AUTH_TOKEN（不会传给任务容器）")
    if pc.base_url and not pc.base_url.startswith(("https://", "http://")):
        pc.errors.append("ANTHROPIC_BASE_URL 必须以 http:// 或 https:// 开头")
    if pc.base_url.startswith("http://") and not any(h in pc.base_url for h in ("localhost", "127.0.0.1", "host.docker.internal", "fake-anthropic")):
        pc.notes.append("ANTHROPIC_BASE_URL 使用明文 http，密钥会以明文传输")
    if not pc.model:
        pc.notes.append("未设置 ANTHROPIC_MODEL：CLI 将请求其默认模型 ID，第三方供应商可能不存在该模型")
    return pc


def task_container_env(env: dict | None = None) -> tuple[dict, ProviderConfig]:
    """Environment forwarded to a task container (secrets included — see ARCHITECTURE.md §密钥)."""
    env = env if env is not None else os.environ
    pc = provider_from_env(env)
    out = {k: env[k] for k in PROVIDER_PASSTHROUGH if env.get(k, "").strip()}
    if pc.auth_mode == "auth_token":
        out["ANTHROPIC_AUTH_TOKEN"] = pc.credential
    elif pc.auth_mode == "api_key":
        out["ANTHROPIC_API_KEY"] = pc.credential
    model = out.get("ANTHROPIC_MODEL")
    if model:
        # Background/auxiliary calls (haiku alias, subagents) must not request models the provider lacks.
        for k in ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
            out.setdefault(k, model)
    out.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    out.setdefault("DISABLE_TELEMETRY", "1")
    out.setdefault("DISABLE_AUTOUPDATER", "1")
    if pc.base_url and "anthropic.com" not in pc.base_url:
        out.setdefault("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "1")
    if _bool_env(env, "IMAGE_API_ENABLED"):
        for k in ("IMAGE_API_BASE_URL", "IMAGE_API_KEY", "IMAGE_MODEL_ID", "IMAGE_API_PROTOCOL"):
            if env.get(k):
                out[k] = env[k]
    return out, pc


def _bool_env(env: dict, name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    data_dir: Path
    profiles_dir: Path
    secret_key: str
    supervisor_token: str
    cookie_secure: bool
    max_concurrency: int
    task_timeout_s: int
    agent_timeout_s: int
    build_timeout_s: int
    game_test_timeout_s: int
    max_repair_rounds: int
    upload_max_bytes: int
    upload_min_bytes: int
    max_projects_per_user: int
    project_disk_quota_mb: int
    artifact_keep_per_project: int
    mcp_evidence_max_mb: int
    allow_experimental: bool
    session_retention_days: int
    supervisor_lost_after_s: int
    partial_messages: bool
    container_cpus: str
    container_memory: str
    container_pids: int
    db_dir: Path | None = None
    db_volume_dir: Path | None = Path("/db")
    db_backup_keep: int = 10
    price_input_per_mtok: float = 4.8
    price_output_per_mtok: float = 24.0
    price_cache_write_per_mtok: float = 6.0
    price_cache_read_per_mtok: float = 0.24

    def prices(self) -> dict:
        """USD per million tokens, snapshotted into every usage record."""
        return {"input": self.price_input_per_mtok, "output": self.price_output_per_mtok,
                "cache_write": self.price_cache_write_per_mtok, "cache_read": self.price_cache_read_per_mtok}

    @property
    def db_path(self) -> Path:
        return (self.db_dir or self.data_dir / "db") / "modstudio.sqlite"

    def limits(self) -> dict:
        return {
            "task_timeout_s": self.task_timeout_s, "agent_timeout_s": self.agent_timeout_s,
            "build_timeout_s": self.build_timeout_s, "game_test_timeout_s": self.game_test_timeout_s,
            "max_repair_rounds": self.max_repair_rounds, "partial_messages": self.partial_messages,
        }


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("MODSTUDIO_DATA_DIR", str(ROOT / "data"))).resolve()
    secret = os.environ.get("MODSTUDIO_SECRET_KEY", "")
    sup = os.environ.get("MODSTUDIO_SUPERVISOR_TOKEN", "")
    if len(secret) < 32:
        raise ConfigError("MODSTUDIO_SECRET_KEY 必须设置为至少 32 个字符的随机值（scripts/init_env.sh 会生成）")
    if len(sup) < 32:
        raise ConfigError("MODSTUDIO_SUPERVISOR_TOKEN 必须设置为至少 32 个字符的随机值")
    return Settings(
        data_dir=data_dir,
        profiles_dir=Path(os.environ.get("MODSTUDIO_PROFILES_DIR", str(ROOT / "profiles"))),
        secret_key=secret,
        supervisor_token=sup,
        cookie_secure=_bool("MODSTUDIO_COOKIE_SECURE", False),
        max_concurrency=_int("MODSTUDIO_MAX_CONCURRENCY", 1, 1, 64),
        task_timeout_s=_int("MODSTUDIO_TASK_TIMEOUT_S", 7200, 300),
        agent_timeout_s=_int("MODSTUDIO_AGENT_TIMEOUT_S", 5400, 120),
        build_timeout_s=_int("MODSTUDIO_BUILD_TIMEOUT_S", 2400, 120),
        game_test_timeout_s=_int("MODSTUDIO_GAME_TEST_TIMEOUT_S", 1800, 60),
        max_repair_rounds=_int("MODSTUDIO_MAX_REPAIR_ROUNDS", 3, 0, 20),
        upload_max_bytes=_int("MODSTUDIO_UPLOAD_MAX_BYTES", 5 * 1024 * 1024, 1024),
        upload_min_bytes=_int("MODSTUDIO_UPLOAD_MIN_BYTES", 16, 1),
        max_projects_per_user=_int("MODSTUDIO_MAX_PROJECTS_PER_USER", 20, 1),
        project_disk_quota_mb=_int("MODSTUDIO_PROJECT_DISK_QUOTA_MB", 8192, 256),
        artifact_keep_per_project=_int("MODSTUDIO_ARTIFACT_KEEP", 200, 5),
        mcp_evidence_max_mb=_int("MODSTUDIO_MCP_EVIDENCE_MAX_MB", 64, 1),
        allow_experimental=_bool("MODSTUDIO_ALLOW_EXPERIMENTAL_PROFILES", True),
        session_retention_days=_int("MODSTUDIO_SESSION_RETENTION_DAYS", 3650, 30),
        supervisor_lost_after_s=_int("MODSTUDIO_SUPERVISOR_LOST_AFTER_S", 120, 20),
        partial_messages=_bool("MODSTUDIO_PARTIAL_MESSAGES", False),
        container_cpus=os.environ.get("MODSTUDIO_CONTAINER_CPUS", "4"),
        container_memory=os.environ.get("MODSTUDIO_CONTAINER_MEMORY", "8g"),
        container_pids=_int("MODSTUDIO_CONTAINER_PIDS", 2048, 128),
        # SQLite on a Docker Desktop Windows/macOS bind mount costs ~50 ms per connection and ~66 ms per write
        # (0.2 / 0.14 ms on a Docker volume, measured 2026-11-03): put the database on the compose volume (/db).
        # Chosen at start (scripts/start.ps1 -Db volume|folder); modstudio/dbplace.py carries the data over.
        db_dir=Path(os.environ["MODSTUDIO_DB_DIR"]) if os.environ.get("MODSTUDIO_DB_DIR", "").strip() else None,
        db_volume_dir=Path(os.environ.get("MODSTUDIO_DB_VOLUME_DIR", "").strip() or "/db"),
        db_backup_keep=_int("MODSTUDIO_DB_BACKUP_KEEP", 10, 1),
        price_input_per_mtok=(pin := _price("MODSTUDIO_PRICE_INPUT_PER_MTOK", 4.8)),
        price_output_per_mtok=_price("MODSTUDIO_PRICE_OUTPUT_PER_MTOK", 24.0),
        # Without their own price, cache writes cost 125% and cache reads 5% of the input price (the operator's
        # prices of 2026-11-02: $6 and $0.24 at $4.8 input). Most of Claude Code's input is cache reads.
        price_cache_write_per_mtok=_price("MODSTUDIO_PRICE_CACHE_WRITE_PER_MTOK", round(pin * 1.25, 6)),
        price_cache_read_per_mtok=_price("MODSTUDIO_PRICE_CACHE_READ_PER_MTOK", round(pin * 0.05, 6)),
    )


def redact(text: str, env: dict | None = None) -> str:
    """Remove known secret values from text before it is stored or shown."""
    env = env if env is not None else os.environ
    for k in SECRET_KEYS:
        v = env.get(k, "")
        if v and len(v) >= 8:
            text = text.replace(v, f"[{k} 已隐藏]")
    return text
