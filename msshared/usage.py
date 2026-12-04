"""Token usage of one Claude Code run, and its cost at the operator's prices.

Source of truth is Claude Code itself (stream-json `result` event, 2.1.312, measured 2026-11-02):
- `model_usage_since_last_result`: tokens of this run, per model (all models the run used);
- `usage`: tokens of this run (fallback);
- NOT `modelUsage`: it is cumulative over a resumed session (200, 400, 600 … on consecutive --resume runs);
- NOT `total_cost_usd`/`costUSD`: Claude Code's own Anthropic price table (`costBasis: "unknown"` for other models);
- NOT the `usage` of streamed assistant events: output_tokens there is the message_start value (1), not final.
A run that ends without a `result` (timeout, cancel, crash) is counted from the session transcript, whose
assistant entries carry each API message's final usage.
"""
from __future__ import annotations

import json
from pathlib import Path

TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_MODEL_KEYS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
               "cacheCreationInputTokens": "cache_creation_input_tokens", "cacheReadInputTokens": "cache_read_input_tokens"}
MAX_TOKENS = 10**10


def _n(v) -> int:
    return max(0, min(MAX_TOKENS, int(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _empty() -> dict:
    return {k: 0 for k in TOKENS}


def from_result(result: dict | None) -> dict | None:
    """{input_tokens, output_tokens, cache_*, models: {name: {...}}, source} for this run, or None."""
    if not isinstance(result, dict):
        return None
    per_model = result.get("model_usage_since_last_result")
    if isinstance(per_model, dict) and per_model:
        total, models = _empty(), {}
        for name, mu in per_model.items():
            if not isinstance(mu, dict):
                continue
            m = {ours: _n(mu.get(theirs)) for theirs, ours in _MODEL_KEYS.items()}
            models[str(name)[:100]] = m
            for k in TOKENS:
                total[k] += m[k]
        return {**total, "models": models, "source": "result"}
    u = result.get("usage")
    if isinstance(u, dict):
        return {**{k: _n(u.get(k)) for k in TOKENS}, "models": {}, "source": "result"}
    return None


def from_transcripts(paths: list[Path], message_ids: set[str]) -> dict | None:
    """Final usage of this run's API messages (by id) from Claude Code session transcripts."""
    seen, total, models = set(), _empty(), {}
    for p in paths:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = e.get("message") if isinstance(e, dict) and e.get("type") == "assistant" else None
            mid = m.get("id") if isinstance(m, dict) else None
            if not mid or mid in seen or mid not in message_ids or not isinstance(m.get("usage"), dict):
                continue  # one API message may be stored as several entries with the same id and usage
            seen.add(mid)
            u = {k: _n(m["usage"].get(k)) for k in TOKENS}
            mm = models.setdefault(str(m.get("model") or "unknown")[:100], _empty())
            for k in TOKENS:
                total[k] += u[k]
                mm[k] += u[k]
    return {**total, "models": models, "source": "transcript"} if seen else None


def normalize(raw) -> dict | None:
    """Bounded copy of a usage dict that came from the task container."""
    if not isinstance(raw, dict):
        return None
    out = {k: _n(raw.get(k)) for k in TOKENS}
    models = raw.get("models") if isinstance(raw.get("models"), dict) else {}
    out["models"] = {str(name)[:100]: {k: _n((v or {}).get(k)) for k in TOKENS} for name, v in list(models.items())[:20] if isinstance(v, dict)}
    out["source"] = raw.get("source") if raw.get("source") in ("result", "transcript", "backfill") else "result"
    return out


def cost(usage: dict, prices: dict) -> float:
    """USD at per-million-token prices {input, output, cache_write, cache_read}."""
    return round((usage["input_tokens"] * prices["input"] + usage["output_tokens"] * prices["output"]
                  + usage["cache_creation_input_tokens"] * prices["cache_write"]
                  + usage["cache_read_input_tokens"] * prices["cache_read"]) / 1_000_000, 6)
