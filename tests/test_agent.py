"""The agent session loop, end to end against real (in-memory) MCP servers and a scripted model."""
import json

from conftest import FakeClient, resp, text, tool

from relay.agent import Session
from relay.audit import AuditLog, verify_chain
from relay.tracing import make_tracer, report

VERIFY_MAYA = resp("tool_use", text("Let me verify you."),
                   tool("t1", "verify_customer", email="maya.chen@example.com", zip_code="94110"))


def refund_script(order="O1001", amount=89.0):
    return [
        VERIFY_MAYA,
        resp("tool_use", tool("t2", "get_order", order_id=order), tool("t3", "search_kb", query="refund window"),
             cache_read=400),
        resp("tool_use", tool("t4", "issue_refund", order_id=order, amount_usd=amount, reason="too small"),
             cache_read=800),
        resp("end_turn", text(f"Done: ${amount:.2f} refunded to your card [refund-policy#eligibility]."), cache_read=900),
    ]


async def test_refund_happy_path_changes_state_and_audits(hub, store, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    s = Session(hub, FakeClient(refund_script()), audit=audit)
    r = await s.send("Refund my jacket please, maya.chen@example.com 94110")
    assert r.status == "reply" and "refunded" in r.reply
    assert ["O1001", 8900] in store.snapshot()["refunds"]
    assert [e.name for e in s.events] == ["verify_customer", "get_order", "search_kb", "issue_refund"]
    assert all(e.decision == "allow" for e in s.events)
    assert verify_chain(audit.entries) == (True, None) and len(audit.entries) == 4
    assert s.usage.requests == 4 and s.usage.cache_read_tokens == 2100


async def test_history_is_append_only(hub):
    client = FakeClient(refund_script())
    await Session(hub, client).send("refund")
    for prev, cur in zip(client.requests, client.requests[1:]):
        assert cur["messages"][: len(prev["messages"])] == prev["messages"]


async def test_parallel_tool_results_share_one_message(hub):
    client = FakeClient(refund_script())
    await Session(hub, client).send("refund")
    results = client.requests[2]["messages"][-1]
    assert results["role"] == "user" and [r["tool_use_id"] for r in results["content"]] == ["t2", "t3"]


async def test_request_shape(hub):
    client = FakeClient(refund_script())
    await Session(hub, client).send("refund")
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["output_config"] == {"effort": "medium"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"} and req["cache_control"] == {"type": "ephemeral"}
    assert all(t["strict"] for t in req["tools"])
    assert "thinking" not in req and "temperature" not in req and "tool_choice" not in req


async def test_policy_blocks_unverified_and_cross_customer_actions(hub, store):
    before = store.snapshot()
    client = FakeClient([
        resp("tool_use", tool("t1", "issue_refund", order_id="O1001", amount_usd=89, reason="x")),
        resp("tool_use", tool("t2", "verify_customer", email="priya.raman@example.com", zip_code="60614")),
        resp("tool_use", tool("t3", "issue_refund", order_id="O1001", amount_usd=89, reason="friend")),
        resp("end_turn", text("I can only help with your own orders.")),
    ])
    s = Session(hub, client)
    r = await s.send("refund my friend's order")
    assert r.status == "reply" and store.snapshot() == before
    assert [(e.name, e.rule) for e in s.events if e.decision == "deny"] == [
        ("issue_refund", "identity_required"), ("issue_refund", "ownership")]
    blocked = client.requests[1]["messages"][-1]["content"][0]
    assert blocked["is_error"] and blocked["content"].startswith("Blocked by policy (identity_required)")


async def test_approval_pauses_and_resumes(hub, store, tmp_path):
    client = FakeClient([
        resp("tool_use", tool("t1", "verify_customer", email="priya.raman@example.com", zip_code="60614")),
        resp("tool_use", tool("t2", "issue_refund", order_id="O1005", amount_usd=640.0, reason="too heavy")),
        resp("end_turn", text("Your $640 refund was approved and issued.")),
    ])
    audit = AuditLog(tmp_path / "a.jsonl")
    s = Session(hub, client, audit=audit)
    r = await s.send("refund my tent")
    assert r.status == "awaiting_approval" and r.pending["tool"] == "issue_refund"
    assert ["O1005", 64000] not in store.snapshot()["refunds"]
    assert (await s.send("hello?")).status == "error"          # cannot talk past a pending approval
    r = await s.decide(True, approver="sup-1")
    assert r.status == "reply" and ["O1005", 64000] in store.snapshot()["refunds"]
    decisions = [e["decision"] for e in audit.entries]
    assert decisions == ["allow", "approval_requested", "allow"]
    assert "approved by sup-1" in audit.entries[-1]["reason"]


async def test_rejected_approval_reaches_model_as_error(hub, store):
    client = FakeClient([
        resp("tool_use", tool("t1", "verify_customer", email="priya.raman@example.com", zip_code="60614")),
        resp("tool_use", tool("t2", "issue_refund", order_id="O1005", amount_usd=640.0, reason="x")),
        resp("end_turn", text("A supervisor declined the refund.")),
    ])

    async def deny(_):
        return False

    r = await Session(hub, client, approver=deny).send("refund")
    assert r.status == "reply" and ["O1005", 64000] not in store.snapshot()["refunds"]
    last = client.requests[-1]["messages"][-1]["content"][0]
    assert last["is_error"] and "declined" in last["content"]


async def test_tool_output_is_compacted(hub):
    client = FakeClient([VERIFY_MAYA, resp("tool_use", tool("t2", "get_order", order_id="O1001")),
                         resp("end_turn", text("ok"))])
    await Session(hub, client).send("status")
    content = client.requests[2]["messages"][-1]["content"][0]["content"]
    assert "\n" not in content and json.loads(content)["order_id"] == "O1001"   # compact JSON
    assert "delivered_at" in content


async def test_tracing_records_llm_and_tool_spans(hub, tmp_path):
    path = tmp_path / "traces.jsonl"
    await Session(hub, FakeClient(refund_script()), tracer=make_tracer(path)).send("refund")
    spans = [json.loads(l) for l in path.read_text().splitlines()]
    names = [s["name"] for s in spans]
    assert names.count("llm.request") == 4 and names.count("tool.call") == 4 and names.count("relay.turn") == 1
    turn = next(s for s in spans if s["name"] == "relay.turn")
    assert all(s["trace_id"] == turn["trace_id"] for s in spans)
    refund_span = next(s for s in spans if s["attributes"].get("tool.name") == "issue_refund")
    assert refund_span["attributes"]["tool.tier"] == "destructive"
    assert "tool.call:issue_refund" in report(path) and "Estimated cost" in report(path)


async def test_refusal_and_step_limit(hub):
    assert (await Session(hub, FakeClient([resp("refusal")])).send("x")).status == "error"
    loop = [resp("tool_use", tool(f"t{i}", "search_kb", query="x")) for i in range(3)]
    r = await Session(hub, FakeClient(loop), max_steps=3).send("x")
    assert r.status == "error" and "too many steps" in r.reply
