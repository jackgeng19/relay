"""MCP hub discovery/schemas/routing and the policy engine."""
import pytest

from relay.hub import MCPHub, default_servers
from relay.policy import PolicyEngine, SessionState


async def test_hub_discovers_tools_and_tiers(hub):
    assert len(hub.tools) == 14
    assert hub.tools["get_order"].tier == "read"
    assert hub.tools["update_shipping_address"].tier == "write"
    assert hub.tools["issue_refund"].tier == "destructive"
    assert hub.tools["search_kb"].server == "kb"


async def test_claude_tool_schemas_are_strict_and_stable(hub):
    tools = hub.claude_tools()
    assert [t["name"] for t in tools] == sorted(t["name"] for t in tools)
    refund = next(t for t in tools if t["name"] == "issue_refund")
    assert refund["strict"] is True
    s = refund["input_schema"]
    assert s["additionalProperties"] is False and s["required"] == ["amount_usd", "order_id", "reason"]
    assert "title" not in s and all("title" not in p for p in s["properties"].values())
    assert s["properties"]["amount_usd"]["type"] == "number"


async def test_hub_surfaces_domain_errors(hub):
    text, err = await hub.call("issue_refund", {"order_id": "O1003", "amount_usd": 5, "reason": "x"})
    assert err and "30-day" in text
    text, err = await hub.call("nope", {})
    assert err


async def test_stdio_servers_end_to_end(store):
    """Same tools over real subprocesses (how Relay runs in production)."""
    async with MCPHub(default_servers(store.path)) as h:
        text, err = await h.call("get_order", {"order_id": "O1005"})
        assert not err and '"total_usd": 640.0' in text


@pytest.fixture
def engine(hub):
    return PolicyEngine(hub.tools, hub.call)


async def test_identity_required_before_customer_data(engine):
    st = SessionState()
    d = await engine.evaluate(st, "get_order", {"order_id": "O1001"})
    assert d.effect == "deny" and d.rule == "identity_required"
    assert (await engine.evaluate(st, "search_kb", {"query": "refund"})).effect == "allow"
    assert (await engine.evaluate(st, "verify_customer", {"email": "a", "zip_code": "b"})).effect == "allow"


async def test_ownership_is_resolved_through_mcp(engine):
    st = SessionState(verified_customer="C003")
    d = await engine.evaluate(st, "issue_refund", {"order_id": "O1001", "amount_usd": 89, "reason": "x"})
    assert d.effect == "deny" and d.rule == "ownership"
    d = await engine.evaluate(st, "get_ticket", {"ticket_id": "T501"})
    assert d.rule == "ownership"
    assert (await engine.evaluate(st, "list_orders", {"customer_id": "C001"})).rule == "ownership"
    assert (await engine.evaluate(st, "get_order", {"order_id": "O1005"})).effect == "allow"


async def test_refund_threshold_and_session_cap(engine):
    st = SessionState(verified_customer="C003")
    d = await engine.evaluate(st, "issue_refund", {"order_id": "O1005", "amount_usd": 640, "reason": "x"})
    assert d.effect == "approval" and d.rule == "high_value_order"
    st.refunded_usd = 900
    d = await engine.evaluate(st, "issue_refund", {"order_id": "O1005", "amount_usd": 200, "reason": "x"})
    assert d.effect == "deny" and d.rule == "session_refund_cap"


async def test_verification_lockout(engine):
    st = SessionState()
    for _ in range(3):
        engine.observe(st, "verify_customer", {}, '{"verified": false}', False)
    d = await engine.evaluate(st, "verify_customer", {"email": "maya.chen@example.com", "zip_code": "94110"})
    assert d.effect == "deny" and d.rule == "verification_locked"


async def test_observe_tracks_verification_and_refunds(engine):
    st = SessionState()
    engine.observe(st, "verify_customer", {}, '{"verified": true, "customer_id": "C001"}', False)
    engine.observe(st, "issue_refund", {}, '{"refunded_usd": 89.0}', False)
    assert st.verified_customer == "C001" and st.refunded_usd == 89.0
