import json

from msshared import usage as u

PRICES = {"input": 4.8, "output": 24.0, "cache_write": 4.8, "cache_read": 4.8}


def test_per_run_usage_never_the_cumulative_model_usage():
    # second --resume run of a session, as Claude Code 2.1.312 reports it: modelUsage is cumulative
    result = {"usage": {"input_tokens": 200, "output_tokens": 40, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
              "modelUsage": {"m": {"inputTokens": 400, "outputTokens": 80, "costUSD": 9}},
              "model_usage_since_last_result": {"m": {"inputTokens": 150, "outputTokens": 30, "cacheReadInputTokens": 40, "cacheCreationInputTokens": 10},
                                                "haiku": {"inputTokens": 50, "outputTokens": 10}},
              "total_cost_usd": 123}
    got = u.from_result(result)
    assert (got["input_tokens"], got["output_tokens"], got["cache_read_input_tokens"], got["cache_creation_input_tokens"]) == (200, 40, 40, 10)
    assert set(got["models"]) == {"m", "haiku"} and got["source"] == "result"
    no_since = {k: v for k, v in result.items() if k != "model_usage_since_last_result"}
    assert u.from_result(no_since)["input_tokens"] == 200 and u.from_result(no_since)["output_tokens"] == 40
    assert u.from_result({"modelUsage": result["modelUsage"]}) is None and u.from_result(None) is None


def test_cost_at_operator_prices():
    one_m = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    assert u.cost(one_m, PRICES) == 28.8
    cached = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 500_000, "cache_read_input_tokens": 500_000}
    assert u.cost(cached, PRICES) == 4.8  # cache tokens are input tokens at the input price by default
    assert u.cost(cached, {**PRICES, "cache_read": 0.48}) == round((500_000 * 4.8 + 500_000 * 0.48) / 1e6, 6)


def test_transcript_fallback_counts_each_message_of_this_run_once(tmp_path):
    def entry(mid, out, model="m"):
        return json.dumps({"type": "assistant", "message": {"id": mid, "model": model, "usage": {"input_tokens": 100, "output_tokens": out}}})
    main = tmp_path / "s.jsonl"
    main.write_text("\n".join([entry("old", 99), entry("a", 20), entry("a", 20), "not json", json.dumps({"type": "user"}), entry("b", 5)]))
    sub = tmp_path / "s" / "subagents" / "x.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(entry("c", 7, "haiku"))
    got = u.from_transcripts([main, sub, tmp_path / "missing.jsonl"], {"a", "b", "c"})
    assert (got["input_tokens"], got["output_tokens"], got["source"]) == (300, 32, "transcript")
    assert got["models"]["haiku"]["output_tokens"] == 7
    assert u.from_transcripts([main], set()) is None


def test_normalize_bounds_container_input():
    n = u.normalize({"input_tokens": -5, "output_tokens": 1e30, "cache_read_input_tokens": "9", "models": {"x" * 300: {"input_tokens": 3}}, "source": "evil"})
    assert n["input_tokens"] == 0 and n["output_tokens"] == u.MAX_TOKENS and n["cache_read_input_tokens"] == 0
    assert list(n["models"]) == ["x" * 100] and n["source"] == "result"
    assert u.normalize("nope") is None


def test_cache_prices_default_to_ratios_of_the_input_price(monkeypatch):
    from modstudio.config import load_settings
    monkeypatch.setenv("MODSTUDIO_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("MODSTUDIO_SUPERVISOR_TOKEN", "t" * 40)
    for k in ("INPUT", "OUTPUT", "CACHE_WRITE", "CACHE_READ"):
        monkeypatch.delenv(f"MODSTUDIO_PRICE_{k}_PER_MTOK", raising=False)
    assert load_settings().prices() == {"input": 4.8, "output": 24.0, "cache_write": 6.0, "cache_read": 0.24}
    monkeypatch.setenv("MODSTUDIO_PRICE_INPUT_PER_MTOK", "3")
    monkeypatch.setenv("MODSTUDIO_PRICE_CACHE_READ_PER_MTOK", "0.1")
    assert load_settings().prices() == {"input": 3.0, "output": 24.0, "cache_write": 3.75, "cache_read": 0.1}
