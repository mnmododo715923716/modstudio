"""One-sentence mod idea -> detailed requirements draft (2026-11-08).

The user types one sentence on the "new project" page; the web asks the configured model (one Messages API
call, same provider and model as Claude Code) to expand it into a requirements document with a suggested name,
Mod ID and description. Nothing is created: the draft fills the form, the user reviews and edits it, and only
the normal "create project" step hands it to Claude Code. The call is billed to the user (usage record without
a project) and limited per user."""
from __future__ import annotations

import json
import re
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from msshared import usage as usages
from msshared.ids import validate_mod_id
from msshared.profiles import public_view
from . import db
from .auth import User, current_user
from .config import provider_from_env
from .provider_check import _headers

router = APIRouter(prefix="/api")

PURPOSE = "requirements_draft"
MAX_PER_HOUR = 20
MAX_REQUIREMENTS = 20000  # same limit as a project's requirements
MARKER = "[MODSTUDIO_REQUIREMENTS_DRAFT]"  # lets the test-mode fake model recognise the request

SYSTEM = MARKER + """
你是 Minecraft 模组的需求分析师。用户只用一句话描述想要的模组，你要把它扩写成交给 AI 开发者（Claude Code）的详细开发需求，
用户会先审核修改，再交给开发者。

目标版本：{display}（Minecraft {minecraft}，{loader} {loader_version}，游戏 Java {java}）。
开发平台能做的：编写模组代码；用程序生成像素风纹理、GUI 背景、模型和中英文语言文件；构建后在游戏里自动启动并检查模组加载。

写需求时：
- 范围要适中，一轮开发能完成。不要擅自扩大需求；用户没说的细节用合理的默认值，并写进 assumptions。
- 只做这一个模组，不依赖其他模组（用户明确要求、或 Fabric 项目需要 Fabric API 时除外），不改游戏版本。
- 写具体：方块/物品的中英文名称、获取或合成方式、数值、界面布局、交互方式；涉及机器时写清输入、输出、耗时、能源。
- 写清验收标准：在游戏里怎样一步步确认功能做好了。
- 不要写代码，也不要写实现细节（类名、事件名）。

只输出一个 JSON 对象，不要输出任何其他文字：
{{"name": "模组中文名，不超过 20 字",
  "mod_id": "小写英文字母开头，只含小写字母、数字、下划线，2 到 40 个字符",
  "description": "一句话简介，不超过 60 字",
  "requirements": "Markdown 需求文档，依次使用这些小节：## 概述、## 功能清单、## 方块与物品、## 合成与获取、## 界面（没有就写“无”）、## 数值与平衡、## 美术风格、## 验收标准、## 不在本次范围",
  "assumptions": ["你替用户做的假设"],
  "questions": ["建议用户确认的问题，可以为空数组"]}}"""


class DraftIn(BaseModel):
    idea: str = Field(min_length=2, max_length=500)
    profile_id: str = Field(max_length=64)


def _extract_json(text: str):
    """The model is asked for bare JSON; tolerate ```json fences or text around the object."""
    for candidate in (text, re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())):
        try:
            return json.loads(candidate)
        except ValueError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            return None
    return None


def _str_list(v, n=10, size=200) -> list[str]:
    return [str(x).strip()[:size] for x in v if str(x).strip()][:n] if isinstance(v, list) else []


def normalize_draft(text: str) -> dict:
    """Bounded, validated draft. Unparseable output becomes the requirements text, so nothing is lost."""
    data = _extract_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("requirements"), str):
        return {"name": "", "mod_id": "", "description": "", "requirements": text.strip()[:MAX_REQUIREMENTS],
                "assumptions": [], "questions": [], "warning": "模型没有按格式返回，已把原文放进需求，请自行整理名称与 Mod ID"}
    mod_id = str(data.get("mod_id") or "").strip().lower()
    try:
        mod_id = validate_mod_id(mod_id)
    except ValueError:
        mod_id = ""
    return {"name": " ".join(str(data.get("name") or "").split())[:80], "mod_id": mod_id,
            "description": " ".join(str(data.get("description") or "").split())[:300],
            "requirements": data["requirements"].strip()[:MAX_REQUIREMENTS],
            "assumptions": _str_list(data.get("assumptions")), "questions": _str_list(data.get("questions"))}


def call_model(system: str, idea: str, timeout: float = 180.0) -> dict:
    """One non-streaming Messages API call with the platform's provider settings: {"text", "usage", "model"}."""
    pc = provider_from_env()
    if pc.errors:
        raise HTTPException(503, "管理员尚未正确配置模型供应商，暂时无法生成需求")
    base = (pc.base_url or "https://api.anthropic.com").rstrip("/")
    body = {"model": pc.model or "claude-sonnet-4-5", "max_tokens": 6000, "system": system,
            "messages": [{"role": "user", "content": f"用户的一句话需求（用户输入）：\n<<<\n{idea}\n>>>"}]}
    try:
        r = httpx.post(f"{base}/v1/messages", headers=_headers(pc), json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"连接模型供应商失败：{type(exc).__name__}")
    if r.status_code != 200:
        raise HTTPException(502, f"模型供应商返回 HTTP {r.status_code}，请稍后重试")
    try:
        data = r.json()
    except ValueError:
        raise HTTPException(502, "模型供应商返回的不是 JSON")
    text = "".join(b.get("text", "") for b in data.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
    return {"text": text, "usage": data.get("usage"), "model": data.get("model") or body["model"]}


@router.post("/drafts/requirements")
def draft_requirements(body: DraftIn, request: Request, user: User = Depends(current_user)):
    st = request.app.state
    profile = st.profiles.get(body.profile_id)
    if not profile:
        raise HTTPException(400, "未知的版本组合")
    since = time.time() - 3600
    used = db.one("SELECT COUNT(*) n FROM usage_records WHERE user_id=? AND purpose=? AND created_at>?", (user.id, PURPOSE, since))["n"]
    if used >= MAX_PER_HOUR:
        raise HTTPException(429, f"每小时最多生成 {MAX_PER_HOUR} 次需求，请稍后再试")
    view = public_view(profile, True)
    system = SYSTEM.format(display=view["display_name"], minecraft=profile["minecraft"], loader=profile["loader"],
                           loader_version=profile["loader_version"], java=profile["java"]["game"])
    res = call_model(system, " ".join(body.idea.split()))
    cost = None
    u = usages.normalize({**(res["usage"] or {}), "models": {res["model"]: res["usage"] or {}}}) if isinstance(res["usage"], dict) else None
    if u is not None:
        prices = st.settings.prices()
        cost = usages.cost(u, prices)
        with db.tx() as c:
            c.execute("INSERT INTO usage_records(project_id, task_id, user_id, purpose, session_id, source, input_tokens, output_tokens, "
                      "cache_creation_tokens, cache_read_tokens, models, price_input, price_output, price_cache_write, price_cache_read, "
                      "cost_usd, dedupe_key, created_at) VALUES (NULL, NULL, ?, ?, '', 'result', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (user.id, PURPOSE, u["input_tokens"], u["output_tokens"], u["cache_creation_input_tokens"], u["cache_read_input_tokens"],
                       db.jdumps(u["models"]), prices["input"], prices["output"], prices["cache_write"], prices["cache_read"], cost,
                       f"draft:{user.id}:{time.time_ns()}", time.time()))
    draft = normalize_draft(res["text"])
    draft["cost_usd"] = cost
    return draft
