"""OpenTelemetry tracing.

Spans: `relay.turn` (one customer message) > `llm.request` (one model call, with token usage) and
`tool.call` (one tool call, with the policy decision). Spans go to a local JSONL file, and also to
an OTLP collector (Jaeger, Honeycomb, Grafana...) when OTEL_EXPORTER_OTLP_ENDPOINT is set and the
`otlp` extra is installed. `relay traces report` turns the JSONL into latency/cost tables.
"""
from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

from .context import PRICING


class JsonlSpanExporter(SpanExporter):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans) -> SpanExportResult:
        with self.path.open("a") as f:
            for s in spans:
                f.write(json.dumps({
                    "name": s.name,
                    "trace_id": format(s.context.trace_id, "032x"),
                    "span_id": format(s.context.span_id, "016x"),
                    "parent_id": format(s.parent.span_id, "016x") if s.parent else None,
                    "start_ns": s.start_time, "end_ns": s.end_time,
                    "duration_ms": round((s.end_time - s.start_time) / 1e6, 2),
                    "status": s.status.status_code.name,
                    "attributes": dict(s.attributes or {}),
                }) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


def make_tracer(jsonl_path: str | Path | None = None, service: str = "relay"):
    """A tracer that is NOT installed globally, so tests and eval workers can each have their own."""
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    if jsonl_path:
        provider.add_span_processor(SimpleSpanProcessor(JsonlSpanExporter(jsonl_path)))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        except ImportError:
            pass
    return provider.get_tracer("relay")


def noop_tracer():
    return trace.NoOpTracer()


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def report(path: str | Path) -> str:
    spans = [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]
    groups: dict[str, list[float]] = defaultdict(list)
    tokens = defaultdict(lambda: defaultdict(int))
    decisions = defaultdict(int)
    for s in spans:
        a = s["attributes"]
        key = f"tool.call:{a.get('tool.name')}" if s["name"] == "tool.call" else s["name"]
        groups[key].append(s["duration_ms"])
        if s["name"] == "llm.request":
            m = a.get("gen_ai.request.model", "?")
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                tokens[m][k] += int(a.get(f"gen_ai.usage.{k}", 0))
        if s["name"] == "tool.call":
            decisions[a.get("policy.decision", "?")] += 1
    lines = ["| span | count | p50 ms | p95 ms | mean ms |", "|---|---|---|---|---|"]
    for k in sorted(groups, key=lambda k: -sum(groups[k])):
        xs = groups[k]
        lines.append(f"| {k} | {len(xs)} | {_pct(xs, .5):.0f} | {_pct(xs, .95):.0f} | {statistics.mean(xs):.0f} |")
    cost = 0.0
    lines += ["", "| model | input | output | cache read | cache write |", "|---|---|---|---|---|"]
    for m, t in tokens.items():
        pin, pout, pcr, pcw = PRICING.get(m, PRICING["claude-opus-5-5"])
        cost += (t["input_tokens"] * pin + t["output_tokens"] * pout + t["cache_read_tokens"] * pcr +
                 t["cache_write_tokens"] * pcw) / 1e6
        lines.append(f"| {m} | {t['input_tokens']:,} | {t['output_tokens']:,} | {t['cache_read_tokens']:,} | "
                     f"{t['cache_write_tokens']:,} |")
    lines += ["", f"Estimated cost: ${cost:.4f}",
              "Policy decisions: " + ", ".join(f"{k}={v}" for k, v in sorted(decisions.items()))]
    return "\n".join(lines)
