"""Context control: shrink tool output before it enters the conversation, and account for tokens/cost.

The conversation itself is append-only (never edited after it is sent), which keeps the prompt cache
warm and keeps thinking blocks valid. So size control happens at the door: JSON results are pruned
(empty fields dropped, long strings and lists cut with a visible marker) before being admitted.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

# USD per million tokens: input, output, cache read, cache write (5-minute TTL)
PRICING = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


def _prune(v, max_str: int, max_list: int):
    if isinstance(v, dict):
        return {k: _prune(x, max_str, max_list) for k, x in v.items() if x not in (None, "", [], {})}
    if isinstance(v, list):
        out = [_prune(x, max_str, max_list) for x in v[:max_list]]
        if len(v) > max_list:
            out.append(f"... {len(v) - max_list} more items omitted")
        return out
    if isinstance(v, str) and len(v) > max_str:
        return v[:max_str] + f" ... [{len(v) - max_str} chars omitted]"
    return v


def compact(text: str, max_chars: int = 6000, max_str: int = 1200, max_list: int = 25) -> str:
    """Compact a tool result. JSON is pruned and re-serialized without indentation; anything still
    too long is cut with a marker so the model knows it is looking at a partial result."""
    try:
        text = json.dumps(_prune(json.loads(text), max_str, max_list), separators=(",", ":"), ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        pass
    if len(text) > max_chars:
        text = text[:max_chars] + f" ... [truncated {len(text) - max_chars} chars; request a narrower result]"
    return text


@dataclass
class Usage:
    model: str = "claude-opus-5-5"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    requests: int = 0
    by_model: dict = field(default_factory=dict)

    def add(self, u, model: str | None = None) -> dict:
        model = model or self.model
        d = {"input_tokens": getattr(u, "input_tokens", 0) or 0,
             "output_tokens": getattr(u, "output_tokens", 0) or 0,
             "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
             "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0}
        self.input_tokens += d["input_tokens"]
        self.output_tokens += d["output_tokens"]
        self.cache_read_tokens += d["cache_read_tokens"]
        self.cache_write_tokens += d["cache_write_tokens"]
        self.requests += 1
        m = self.by_model.setdefault(model, {k: 0 for k in d})
        for k, v in d.items():
            m[k] += v
        return d

    @property
    def cost_usd(self) -> float:
        total = 0.0
        for model, m in self.by_model.items():
            pin, pout, pcr, pcw = PRICING.get(model, PRICING["claude-opus-5-5"])
            total += (m["input_tokens"] * pin + m["output_tokens"] * pout +
                      m["cache_read_tokens"] * pcr + m["cache_write_tokens"] * pcw) / 1e6
        return total

    @property
    def cache_hit_rate(self) -> float:
        denom = self.input_tokens + self.cache_read_tokens + self.cache_write_tokens
        return self.cache_read_tokens / denom if denom else 0.0

    def as_dict(self) -> dict:
        return {"requests": self.requests, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens, "cache_write_tokens": self.cache_write_tokens,
                "cache_hit_rate": round(self.cache_hit_rate, 3), "cost_usd": round(self.cost_usd, 4)}
