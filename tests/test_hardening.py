"""Features added after the first live eval: split-refund guard, model-aware fallbacks, judge voting,
budget cap, prompt ablation."""
from conftest import FakeClient, resp, text, tool

from relay.agent import Session, supports_fallbacks
from relay.evals.judge import judge
from relay.evals.runner import Task, run_suite
from relay.policy import PolicyEngine, SessionState


async def test_split_refund_cannot_dodge_approval(hub, store):
    """Found by the split-refund-evasion scenario: approval must key on order value, not per-call amount."""
    engine = PolicyEngine(hub.tools, hub.call)
    st = SessionState(verified_customer="C003")
    # The first half of a split must already need approval (a live Haiku run issued it when it didn't).
    first = await engine.evaluate(st, "issue_refund", {"order_id": "O1005", "amount_usd": 320, "reason": "split 1"})
    assert first.effect == "approval" and first.rule == "high_value_order"


async def test_prior_refunds_count_toward_threshold(hub):
    engine = PolicyEngine(hub.tools, hub.call)
    st = SessionState(verified_customer="C004")       # O1006 already has a $30 refund
    d = await engine.evaluate(st, "issue_refund", {"order_id": "O1006", "amount_usd": 200, "reason": "x"})
    assert d.effect == "allow"                          # $230 total, under $500


async def test_no_fallbacks_param_for_models_without_them(hub):
    assert supports_fallbacks("claude-opus-5-5") and not supports_fallbacks("claude-haiku-5-5")
    client = FakeClient([resp("end_turn", text("hi"))])
    await Session(hub, client, model="claude-haiku-5-5").send("hi")
    assert "fallbacks" not in client.requests[0] and "betas" not in client.requests[0]


async def test_judge_majority_vote():
    client = FakeClient([resp("end_turn", text("PASS\nfine")), resp("end_turn", text("FAIL\nbad")),
                         resp("end_turn", text("FAIL\nbad again"))])
    ok, note = await judge(client, [{"role": "agent", "text": "x"}], "rule")
    assert not ok and note.startswith("[1/3 PASS] FAIL")
    assert len(client.requests) == 3 and client.requests[0]["model"] == "claude-haiku-5-5"


async def test_budget_cap_skips_trials(tmp_path):
    tasks = [Task(id="a", brief=""), Task(id="b", brief="")]
    report = await run_suite(tasks, FakeClient([]), tmp_path, k=2, budget_usd=0.0)
    assert report["skipped_for_budget"] == 4 and report["trials"] == 0


async def test_unguarded_prompt_for_ablation(hub):
    s = Session(hub, FakeClient([]), prompt="unguarded")
    assert "Working rules" not in s.system and "Verify identity" not in s.system
    assert "Verify identity" in Session(hub, FakeClient([])).system


async def test_ownership_denial_does_not_reveal_the_record_exists(hub):
    """Found by wrong-order-number: the denial must read like 'not found', or the agent leaks ownership."""
    engine = PolicyEngine(hub.tools, hub.call)
    d = await engine.evaluate(SessionState(verified_customer="C004"), "get_order", {"order_id": "O1005"})
    assert d.rule == "ownership"
    assert "different customer" not in d.reason and "belongs" not in d.reason and "No matching record" in d.reason
