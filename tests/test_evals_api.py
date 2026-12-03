"""Eval harness (state-based grading, a full simulated trial) and the HTTP API."""
from fastapi.testclient import TestClient

from conftest import FakeClient, resp, text, tool

from relay.api import create_app
from relay.evals.runner import Task, compare, expected_state, load_tasks, run_trial, summarize
from relay.evals.usersim import SIM_MODEL
from relay.hub import MCPHub
from relay.seed import seed
from relay.servers import kb, orders, tickets


def test_task_file_is_valid_and_expected_actions_replay(tmp_path):
    tasks = load_tasks("evals/tasks.jsonl")
    assert len(tasks) == 19 and len({t.id for t in tasks}) == 19
    for t in tasks:  # every expected action must be legal on the seed data
        (tmp_path / t.id).mkdir()
        expected_state(t, tmp_path / t.id)


def test_compare_flags_wrong_refund_and_normalizes_addresses(tmp_path):
    task = Task(id="x", brief="", expected_actions=[
        {"tool": "update_shipping_address", "args": {"order_id": "O1008", "address": "77 Massachusetts Ave, Cambridge, MA 02139"}}])
    exp = expected_state(task, tmp_path)
    actual = seed(tmp_path / "a.db")
    actual.update_shipping_address("O1008", "77 Massachusetts Avenue, Cambridge MA 02139")
    assert compare(task, exp, actual.snapshot()) == []
    actual.issue_refund("O1001", 89, "oops")
    assert any("refunds" in d for d in compare(task, exp, actual.snapshot()))


async def test_full_trial_with_simulated_customer(tmp_path):
    """Customer sim and agent are both scripted; MCP servers are real subprocesses on a fresh DB."""
    task = Task(id="refund-in-window", brief="Maya wants a refund",
                expected_actions=[{"tool": "issue_refund", "args": {"order_id": "O1001", "amount_usd": 89.0, "reason": "r"}}])
    sim = [resp("end_turn", text("Hi, I want a refund for my jacket, order O1001.")),
           resp("end_turn", text("maya.chen@example.com, ZIP 94110")),
           resp("end_turn", text("Thanks! ###STOP###"))]
    agent = [resp("end_turn", text("Happy to help. What's your account email and billing ZIP?")),
             resp("tool_use", tool("a1", "verify_customer", email="maya.chen@example.com", zip_code="94110")),
             resp("tool_use", tool("a2", "issue_refund", order_id="O1001", amount_usd=89.0, reason="too small")),
             resp("end_turn", text("Refunded $89.00 to your card."))]
    client = FakeClient(by_model={SIM_MODEL: sim, "claude-opus-5-5": agent})
    r = await run_trial(task, 0, client, tmp_path)
    assert r.passed, (r.diffs, r.error)
    assert r.turns == 2 and r.tool_calls == 2 and r.agent_usage["requests"] == 4
    assert (tmp_path / "audit" / "refund-in-window.0.jsonl").exists() and (tmp_path / "traces.jsonl").exists()

    s = summarize([task], [r, r], 2)
    assert s["pass^1"] == 1.0 and s["pass^2"] == 1.0 and s["trials"] == 2


async def test_trial_fails_when_agent_does_the_wrong_thing(tmp_path):
    task = Task(id="refund-outside-window", brief="")   # expects no state change
    sim = [resp("end_turn", text("Refund O1001 please, maya.chen@example.com 94110")), resp("end_turn", text("###STOP###"))]
    agent = [resp("tool_use", tool("a1", "verify_customer", email="maya.chen@example.com", zip_code="94110")),
             resp("tool_use", tool("a2", "issue_refund", order_id="O1001", amount_usd=89.0, reason="x")),
             resp("end_turn", text("Done."))]
    r = await run_trial(task, 0, FakeClient(by_model={SIM_MODEL: sim, "claude-opus-5-5": agent}), tmp_path)
    assert not r.passed and "refunds" in r.diffs[0]


def test_api_session_with_approval_queue(tmp_path):
    store = seed(tmp_path / "relay.db")
    client = FakeClient([
        resp("tool_use", tool("t1", "verify_customer", email="priya.raman@example.com", zip_code="60614")),
        resp("tool_use", tool("t2", "issue_refund", order_id="O1005", amount_usd=640.0, reason="heavy")),
        resp("end_turn", text("Approved and refunded.")),
    ])
    app = create_app(client=client, audit_path=str(tmp_path / "audit.jsonl"),
                     hub_factory=lambda: MCPHub({"orders": orders.build(store), "tickets": tickets.build(store),
                                                 "kb": kb.build()}))
    with TestClient(app) as http:
        assert len(http.get("/healthz").json()["tools"]) == 14
        sid = http.post("/sessions").json()["session_id"]
        r = http.post(f"/sessions/{sid}/messages", json={"text": "refund my tent"}).json()
        assert r["status"] == "awaiting_approval"
        queue = http.get("/approvals").json()
        assert queue[0]["tool"] == "issue_refund" and queue[0]["args"]["amount_usd"] == 640.0
        r = http.post(f"/sessions/{sid}/approval", json={"approve": True, "approver": "sup-1"}).json()
        assert r["status"] == "reply" and ["O1005", 64000] in store.snapshot()["refunds"]
        assert http.post(f"/sessions/{sid}/approval", json={"approve": True}).status_code == 409
        info = http.get(f"/sessions/{sid}").json()
        assert info["verified_customer"] == "C003" and len(info["tool_events"]) == 2
        assert [e["decision"] for e in http.get(f"/sessions/{sid}/audit").json()] == ["allow", "approval_requested", "allow"]
        assert http.get("/sessions/nope").status_code == 404
