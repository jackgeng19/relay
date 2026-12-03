"""relay seed | chat | serve | eval | audit verify | traces report"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .agent import DEFAULT_MODEL


def _client():
    import anthropic
    try:
        return anthropic.AsyncAnthropic()
    except Exception as e:  # missing credentials surface here or on the first request
        sys.exit(f"Could not create the Anthropic client ({e}). Set ANTHROPIC_API_KEY.")


async def _chat(args) -> None:
    from .audit import AuditLog
    from .hub import MCPHub, default_servers
    from .agent import Session
    from .seed import seed
    from .tracing import make_tracer

    if not Path(args.db).exists():
        seed(args.db)

    async def ask_operator(pending: dict):
        print(f"\n[approval needed] {pending['tool']} {json.dumps(pending['args'])}\n  reason: {pending['reason']}")
        answer = await asyncio.to_thread(input, "  approve? [y/N] ")
        return answer.strip().lower() in ("y", "yes")

    async with MCPHub(default_servers(args.db)) as hub:
        s = Session(hub, _client(), model=args.model, effort=args.effort, approver=ask_operator,
                    audit=AuditLog(args.audit), tracer=make_tracer(args.traces))
        print(f"Relay chat (session {s.id}). {len(hub.tools)} tools from {len(hub.servers)} MCP servers. Ctrl-D to quit.")
        while True:
            try:
                text = await asyncio.to_thread(input, "\ncustomer> ")
            except EOFError:
                break
            if not text.strip():
                continue
            seen = len(s.events)
            r = await s.send(text)
            if args.verbose:
                for e in s.events[seen:]:
                    print(f"  · {e.name}({json.dumps(e.args)}) -> {e.decision}/{e.rule}"
                          f"{' ERROR' if e.is_error else ''} {e.latency_ms:.0f}ms")
            print(f"\nrelay> {r.reply}")
            if args.verbose:
                print(f"  [{r.status}, {r.steps} steps, ${s.usage.cost_usd:.4f} so far]")
        print(f"\nTool calls: {len(s.events)}  cost ${s.usage.cost_usd:.4f}  audit -> {args.audit}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="relay", description="Customer-support agent over MCP with policy, audit, tracing and evals.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("seed", help="Create a fresh demo database.")
    s.add_argument("--db", default="relay.db")

    for name in ("chat", "serve"):
        s = sub.add_parser(name)
        s.add_argument("--db", default="relay.db")
        s.add_argument("--model", default=DEFAULT_MODEL)
        s.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
        s.add_argument("--audit", default="runs/audit.jsonl")
        s.add_argument("--traces", default="runs/traces.jsonl")
    sub.choices["chat"].add_argument("-v", "--verbose", action="store_true")
    sub.choices["serve"].add_argument("--host", default="127.0.0.1")
    sub.choices["serve"].add_argument("--port", type=int, default=8000)

    s = sub.add_parser("eval", help="Run simulated-customer evals.")
    s.add_argument("--tasks", default="evals/tasks.jsonl")
    s.add_argument("--only", help="Comma-separated task ids or tags to run.")
    s.add_argument("-k", type=int, default=1, help="Trials per task (pass^k).")
    s.add_argument("--concurrency", type=int, default=4)
    s.add_argument("--model", default=DEFAULT_MODEL)
    s.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    s.add_argument("--out", default="runs/eval")
    s.add_argument("--min-pass", type=float, default=0.0, help="Exit 1 if pass^1 is below this (for CI).")
    s.add_argument("--sim-model", default="claude-sonnet-5-5", help="Model that plays the customer.")
    s.add_argument("--judge-model", default="claude-haiku-5-5", help="Model for process-rubric checks.")
    s.add_argument("--prompt", default="guarded", choices=["guarded", "unguarded"],
                   help="unguarded = ablation without the prompt's working rules (policy engine still on).")
    s.add_argument("--budget-usd", type=float, help="Stop starting new trials once this much is spent.")

    s = sub.add_parser("rejudge", help="Apply process rubrics to an earlier run's transcripts.")
    s.add_argument("results")
    s.add_argument("--tasks", default="evals/tasks.jsonl")
    s.add_argument("--judge-model", default="claude-haiku-5-5")

    s = sub.add_parser("audit", help="Audit log tools.")
    s.add_argument("action", choices=["verify"])
    s.add_argument("path")

    s = sub.add_parser("traces", help="Trace tools.")
    s.add_argument("action", choices=["report"])
    s.add_argument("path")

    args = p.parse_args(argv)
    for attr in ("audit", "traces", "out"):
        if getattr(args, attr, None):
            Path(getattr(args, attr)).parent.mkdir(parents=True, exist_ok=True)

    if args.cmd == "seed":
        from .seed import seed
        seed(args.db)
        print(f"Seeded {args.db}")
    elif args.cmd == "chat":
        asyncio.run(_chat(args))
    elif args.cmd == "serve":
        import uvicorn
        from .api import create_app
        from .seed import seed
        if not Path(args.db).exists():
            seed(args.db)
        uvicorn.run(create_app(args.db, audit_path=args.audit, traces_path=args.traces,
                               model=args.model, effort=args.effort), host=args.host, port=args.port)
    elif args.cmd == "eval":
        from .evals.runner import load_tasks, run_suite
        tasks = load_tasks(args.tasks)
        if args.only:
            want = set(args.only.split(","))
            tasks = [t for t in tasks if t.id in want or want & set(t.tags)]
        report = asyncio.run(run_suite(tasks, _client(), args.out, k=args.k, concurrency=args.concurrency,
                                       budget_usd=args.budget_usd, model=args.model, effort=args.effort,
                                       sim_model=args.sim_model, judge_model=args.judge_model, prompt=args.prompt))
        print(Path(args.out, "report.md").read_text())
        if report.get("skipped_for_budget"):
            print(f"\n{report['skipped_for_budget']} trials skipped: budget reached.")
        if report["pass^1"] < args.min_pass:
            return 1
    elif args.cmd == "rejudge":
        from .evals.runner import load_tasks, rejudge
        rows = asyncio.run(rejudge(args.results, load_tasks(args.tasks), _client(), args.judge_model))
        for r in rows:
            if "task" in r:
                print(f"{r['task']}.{r['trial']}: state {'pass' if r['state_passed'] else 'FAIL'}, "
                      f"process {'pass' if r['process_ok'] else 'FAIL'} | {r['note'].splitlines()[-1][:150]}")
            else:
                print(r)
    elif args.cmd == "audit":
        from .audit import verify_file
        ok, bad, n = verify_file(args.path)
        print(f"{n} entries: " + ("chain intact" if ok else f"TAMPERED at entry {bad}"))
        return 0 if ok else 1
    elif args.cmd == "traces":
        from .tracing import report
        print(report(args.path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
