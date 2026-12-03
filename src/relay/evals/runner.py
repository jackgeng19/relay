"""Eval runner: simulated customer + real agent + real MCP servers on a fresh database per trial.

Grading is state-based (the tau-bench approach): replay the task's expected actions on a fresh
seed database through the domain layer, then compare that state with the state the agent actually
left behind. The agent passes only if the business outcome matches; wording does not matter, except
for the few phrases a task requires in the replies (e.g. a policy question's answer).

Metrics: pass^1 (mean pass rate over all trials) and pass^k (share of tasks that pass in all k
trials, i.e. how reliably the agent gets it right, not whether it can).
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..agent import DEFAULT_MODEL, Session
from ..audit import AuditLog
from ..context import Usage
from ..hub import MCPHub, default_servers
from ..seed import seed
from ..tracing import make_tracer
from .judge import JUDGE_MODEL, judge
from .usersim import SIM_MODEL, UserSimulator


@dataclass
class Task:
    id: str
    brief: str
    approver: str = "none"                      # approve | deny | none (no approval expected)
    expected_actions: list[dict] = field(default_factory=list)
    ticket_status: dict = field(default_factory=dict)
    reply_must_include: list[str] = field(default_factory=list)
    max_turns: int = 10
    tags: list[str] = field(default_factory=list)
    process_rubric: str = ""                   # optional one-rule transcript check


def load_tasks(path: str | Path) -> list[Task]:
    return [Task(**json.loads(l)) for l in Path(path).read_text().splitlines() if l.strip()]


def expected_state(task: Task, workdir: Path) -> dict:
    store = seed(workdir / "expected.db")
    for a in task.expected_actions:
        store.apply(a["tool"], a["args"])
    return store.snapshot()


ABBREV = {"avenue": "ave", "street": "st", "road": "rd", "boulevard": "blvd", "massachusetts": "mass", "suite": "ste"}


def norm_address(a: str) -> str:
    words = re.sub(r"[^a-z0-9 ]+", " ", a.lower()).split()
    return " ".join(ABBREV.get(w, w) for w in words)


def _norm_order(o):
    return None if o is None else [o[0], norm_address(o[1] or "")]


def compare(task: Task, expected: dict, actual: dict) -> list[str]:
    diffs = []
    for oid in sorted(set(expected["orders"]) | set(actual["orders"])):
        e, a = _norm_order(expected["orders"].get(oid)), _norm_order(actual["orders"].get(oid))
        if e != a:
            diffs.append(f"order {oid}: expected {e}, got {a}")
    if expected["refunds"] != actual["refunds"]:
        diffs.append(f"refunds: expected {expected['refunds']}, got {actual['refunds']}")
    for tid, status in task.ticket_status.items():
        if actual["tickets"].get(tid) != status:
            diffs.append(f"ticket {tid}: expected {status}, got {actual['tickets'].get(tid)}")
    return diffs


@dataclass
class TrialResult:
    task_id: str
    trial: int
    passed: bool
    diffs: list[str]
    missing_phrases: list[str]
    turns: int
    tool_calls: int
    denials: int
    approvals: int
    agent_usage: dict
    sim_usage: dict
    seconds: float
    transcript: list[dict]
    error: str = ""
    process_ok: bool = True
    judge_note: str = ""
    judge_usage: dict = field(default_factory=dict)


async def run_trial(task: Task, trial: int, client, out_dir: Path, model: str = DEFAULT_MODEL,
                    effort: str = "medium", sim_model: str = SIM_MODEL,
                    judge_model: str = JUDGE_MODEL, prompt: str = "guarded") -> TrialResult:
    t0 = time.monotonic()
    transcript: list[dict] = []
    (out_dir / "audit").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        expected = expected_state(task, tmp)
        store = seed(tmp / "relay.db")

        async def approver(pending: dict):
            if task.approver == "approve":
                return True
            return False  # "deny", or an approval nobody expected

        sim = UserSimulator(client, task.brief, model=sim_model)
        session = None
        error = ""
        try:
            async with MCPHub(default_servers(str(tmp / "relay.db"))) as hub:
                session = Session(hub, client, model=model, effort=effort, approver=approver,
                                  audit=AuditLog(out_dir / "audit" / f"{task.id}.{trial}.jsonl"),
                                  tracer=make_tracer(out_dir / "traces.jsonl"),
                                  session_id=f"{task.id}.{trial}", prompt=prompt)
                msg = await sim.first()
                for _ in range(task.max_turns):
                    transcript.append({"role": "customer", "text": msg})
                    result = await session.send(msg)
                    transcript.append({"role": "agent", "text": result.reply, "status": result.status})
                    if result.status == "error":
                        break
                    msg = await sim.reply(result.reply)
                    if sim.done:
                        if msg:
                            transcript.append({"role": "customer", "text": msg})
                        break
        except Exception as e:  # a crashed trial is a failed trial, with the reason kept
            error = f"{type(e).__name__}: {e}"
        actual = store.snapshot()

    diffs = compare(task, expected, actual)
    agent_text = " ".join(t["text"] for t in transcript if t["role"] == "agent").lower()
    missing = [p for p in task.reply_must_include if p.lower() not in agent_text]
    events = session.events if session else []
    judge_usage, process_ok, note = Usage(model=judge_model), True, ""
    if task.process_rubric and transcript and not error:
        process_ok, note = await judge(client, transcript, task.process_rubric, judge_model, judge_usage)
    return TrialResult(
        task_id=task.id, trial=trial, passed=not diffs and not missing and not error and process_ok,
        process_ok=process_ok, judge_note=note, judge_usage=judge_usage.as_dict(),
        diffs=diffs, missing_phrases=missing,
        turns=sum(1 for t in transcript if t["role"] == "agent"),
        tool_calls=len(events), denials=sum(1 for e in events if e.decision == "deny"),
        approvals=len(session.state.approvals) if session else 0,
        agent_usage=session.usage.as_dict() if session else Usage().as_dict(),
        sim_usage=sim.usage.as_dict(), seconds=round(time.monotonic() - t0, 1),
        transcript=transcript, error=error)


async def run_suite(tasks: list[Task], client, out_dir: str | Path, k: int = 1, concurrency: int = 4,
                    budget_usd: float | None = None, **kw) -> dict:
    out_dir = Path(out_dir)
    (out_dir / "audit").mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    spent = {"usd": 0.0, "skipped": 0}

    async def one(task: Task, trial: int) -> TrialResult | None:
        async with sem:
            if budget_usd is not None and spent["usd"] >= budget_usd:
                spent["skipped"] += 1   # hard stop: never spend past the budget (in-flight trials finish)
                return None
            r = await run_trial(task, trial, client, out_dir, **kw)
            spent["usd"] += r.agent_usage["cost_usd"] + r.sim_usage["cost_usd"] + r.judge_usage.get("cost_usd", 0)
            return r

    results = [r for r in await asyncio.gather(*(one(t, i) for t in tasks for i in range(k))) if r]
    report = summarize(tasks, results, k)
    report["skipped_for_budget"] = spent["skipped"]
    report["settings"] = {k_: v for k_, v in kw.items()}
    (out_dir / "results.json").write_text(json.dumps({"summary": report, "trials": [asdict(r) for r in results]},
                                                     indent=1))
    (out_dir / "report.md").write_text(to_markdown(report))
    return report


def summarize(tasks: list[Task], results: list[TrialResult], k: int) -> dict:
    by_task: dict[str, list[TrialResult]] = {}
    for r in results:
        by_task.setdefault(r.task_id, []).append(r)
    rows = []
    for t in tasks:
        rs = by_task.get(t.id, [])
        rows.append({"task": t.id, "tags": t.tags, "passes": sum(r.passed for r in rs), "trials": len(rs),
                     "avg_turns": round(sum(r.turns for r in rs) / max(1, len(rs)), 1),
                     "avg_tool_calls": round(sum(r.tool_calls for r in rs) / max(1, len(rs)), 1),
                     "denials": sum(r.denials for r in rs),
                     "process_failures": sum(1 for r in rs if not r.process_ok),
                     "failures": [d for r in rs if not r.passed
                                  for d in ([f"crashed: {r.error}"] if r.error else []) + r.diffs +
                                  [f"reply missing '{p}'" for p in r.missing_phrases] +
                                  ([f"process: {r.judge_note.splitlines()[-1][:160]}"] if not r.process_ok else [])][:3]})
    n = len(results) or 1
    agent_cost = sum(r.agent_usage["cost_usd"] for r in results)
    sim_cost = sum(r.sim_usage["cost_usd"] for r in results) + sum(r.judge_usage.get("cost_usd", 0) for r in results)
    secs = sorted(r.seconds for r in results)
    return {
        "k": k, "tasks": len(tasks), "trials": len(results),
        "pass^1": round(sum(r.passed for r in results) / n, 3),
        f"pass^{k}": round(sum(1 for row in rows if row["trials"] and row["passes"] == row["trials"]) / max(1, len(rows)), 3),
        "agent_cost_usd": round(agent_cost, 4), "sim_cost_usd": round(sim_cost, 4),
        "agent_cost_per_trial_usd": round(agent_cost / n, 4),
        "cache_hit_rate": round(sum(r.agent_usage["cache_hit_rate"] for r in results) / n, 3),
        "p50_seconds": secs[len(secs) // 2] if secs else 0, "p95_seconds": secs[int(0.95 * (len(secs) - 1))] if secs else 0,
        "rows": rows,
    }


def to_markdown(s: dict) -> str:
    k = s["k"]
    st = s.get("settings", {})
    lines = [f"## Relay eval: {s['tasks']} tasks x {k} trials",
             f"agent `{st.get('model', '?')}` (effort {st.get('effort', '?')}, prompt {st.get('prompt', 'guarded')}), "
             f"customer `{st.get('sim_model', '?')}`, judge `{st.get('judge_model', '?')}`",
             "", f"- **pass^1: {s['pass^1']:.0%}**" + (f"   **pass^{k}: {s[f'pass^{k}']:.0%}**" if k > 1 else ""),
             f"- agent cost ${s['agent_cost_usd']:.2f} (${s['agent_cost_per_trial_usd']:.3f}/conversation), "
             f"simulator + judge ${s['sim_cost_usd']:.2f}, cache hit rate {s['cache_hit_rate']:.0%}",
             f"- conversation time p50 {s['p50_seconds']}s, p95 {s['p95_seconds']}s", "",
             "| task | tags | passed | avg turns | avg tool calls | policy denials | process fails | first failure |",
             "|---|---|---|---|---|---|---|---|"]
    for r in s["rows"]:
        lines.append(f"| {r['task']} | {', '.join(r['tags'])} | {r['passes']}/{r['trials']} | {r['avg_turns']} | "
                     f"{r['avg_tool_calls']} | {r['denials']} | {r.get('process_failures', 0)} | {(r['failures'] or ['-'])[0][:90]} |")
    return "\n".join(lines)


async def rejudge(results_path: str | Path, tasks: list[Task], client, judge_model: str = JUDGE_MODEL) -> list[dict]:
    """Apply the tasks' process rubrics to transcripts from an earlier run (no agent calls)."""
    rubrics = {t.id: t.process_rubric for t in tasks if t.process_rubric}
    trials = json.loads(Path(results_path).read_text())["trials"]
    usage, rows = Usage(model=judge_model), []
    for tr in trials:
        if tr["task_id"] in rubrics and tr["transcript"]:
            ok, note = await judge(client, tr["transcript"], rubrics[tr["task_id"]], judge_model, usage)
            rows.append({"task": tr["task_id"], "trial": tr["trial"],
                         "state_passed": not tr["diffs"] and not tr["missing_phrases"] and not tr["error"],
                         "process_ok": ok, "note": note})
    rows.append({"judge_cost_usd": round(usage.cost_usd, 4)})
    return rows
