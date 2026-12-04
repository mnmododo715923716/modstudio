"""“需要你决定”: a decision the agent asks the web user to make.

The agent ends its turn with a fenced block in its final reply:

    ```modstudio-decision
    {"question": "…", "options": [{"label": "…", "description": "…"}, …], "recommended": 0}
    ```

An AskUserQuestion call (headless Claude Code rejects it: nobody can answer) is converted the same way.
Both the runner and the web server validate with normalize(): the web treats the runner's output as
untrusted, so lengths and counts are bounded and only plain strings survive.
"""
from __future__ import annotations

import json
import re

BLOCK = re.compile(r"```modstudio-decision[ \t]*\r?\n(.*?)\r?\n```[ \t]*", re.S)
MAX_QUESTION, MAX_LABEL, MAX_DESC, MIN_OPTIONS, MAX_OPTIONS = 500, 80, 300, 2, 6


def _text(v, limit: int) -> str:
    return re.sub(r"\s+", " ", v).strip()[:limit] if isinstance(v, str) else ""


def normalize(raw, source: str = "reply") -> dict | None:
    """A clean decision dict, or None when raw is not a usable decision."""
    if not isinstance(raw, dict):
        return None
    question = _text(raw.get("question"), MAX_QUESTION)
    options = []
    raw_options = raw.get("options")
    for o in raw_options if isinstance(raw_options, list) else []:
        o = {"label": o} if isinstance(o, str) else o
        if not isinstance(o, dict):
            continue
        label = _text(o.get("label"), MAX_LABEL)
        if label and label not in (x["label"] for x in options):
            options.append({"label": label, "description": _text(o.get("description"), MAX_DESC)})
    options = options[:MAX_OPTIONS]
    if not question or len(options) < MIN_OPTIONS:
        return None
    rec = raw.get("recommended")
    out = {"question": question, "options": options, "source": source if source in ("reply", "ask_user_question") else "reply"}
    if isinstance(rec, int) and not isinstance(rec, bool) and 0 <= rec < len(options):
        out["recommended"] = rec
    return out


def extract(text: str) -> tuple[dict | None, str]:
    """(decision from the last valid block, reply text with every decision block removed)."""
    decision = None
    for m in BLOCK.finditer(text or ""):
        try:
            decision = normalize(json.loads(m.group(1))) or decision
        except json.JSONDecodeError:
            pass
    return decision, BLOCK.sub("", text or "").strip()


def from_ask_user_question(tool_input) -> dict | None:
    """The first question of an AskUserQuestion call, as a decision. Headless Claude Code (2.1.312) does not
    offer that tool; a call anyway fails with "No such tool available" (an error result, not a permission
    denial), so the runner reads the call's input."""
    qs = (tool_input or {}).get("questions") if isinstance(tool_input, dict) else None
    q = qs[0] if isinstance(qs, list) and qs and isinstance(qs[0], dict) else {}
    return normalize({"question": q.get("question"), "options": q.get("options")}, "ask_user_question")
