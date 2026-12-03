"""Domain rules, KB retrieval, audit chain, context compaction."""
import json

import pytest

from relay.audit import AuditLog, verify_chain, verify_file
from relay.context import Usage, compact
from relay.kb import KnowledgeBase
from relay.store import DomainError


def test_verify_customer(store):
    assert store.verify_customer("Maya.Chen@example.com", "94110")["customer_id"] == "C001"
    assert store.verify_customer("maya.chen@example.com", "94103")["verified"] is False


def test_refund_rules(store):
    with pytest.raises(DomainError, match="outside the 30-day"):
        store.issue_refund("O1003", 10, "x")
    with pytest.raises(DomainError, match="only delivered"):
        store.issue_refund("O1004", 10, "x")
    with pytest.raises(DomainError, match="exceeds the refundable balance of \\$200"):
        store.issue_refund("O1006", 230, "x")
    assert store.issue_refund("O1006", 200, "x")["remaining_refundable_usd"] == 0


def test_cancel_and_address_only_before_shipping(store):
    with pytest.raises(DomainError):
        store.cancel_order("O1004", "x")
    assert store.cancel_order("O1002", "x")["status"] == "cancelled"
    with pytest.raises(DomainError):
        store.update_shipping_address("O1004", "1 Main St, Springfield, IL 62701")


def test_snapshot_and_replay(store):
    before = store.snapshot()
    store.apply("issue_refund", {"order_id": "O1001", "amount_usd": 89, "reason": "r"})
    after = store.snapshot()
    assert ["O1001", 8900] in after["refunds"] and ["O1001", 8900] not in before["refunds"]


def test_kb_search_returns_citable_sections():
    hits = KnowledgeBase().search("refund over 500 needs approval")
    assert hits[0]["cite"] == "refund-policy#approval"
    assert KnowledgeBase().search("melting overheating")[0]["cite"] == "damaged-items#safety-issues"


def test_audit_chain_detects_tampering(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for i in range(5):
        log.append(session_id="s", tool="get_order", args={"order_id": f"O{i}"}, decision="allow")
    assert verify_file(path) == (True, None, 5)
    lines = path.read_text().splitlines()
    entry = json.loads(lines[2])
    entry["args"]["order_id"] = "O999"          # edit one field
    lines[2] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n")
    assert verify_file(path)[:2] == (False, 2)
    entries = [json.loads(l) for l in lines]
    assert verify_chain(entries[:2] + entries[3:])[0] is False  # deleting a line breaks it too


def test_audit_log_resumes_chain_from_file(tmp_path):
    path = tmp_path / "a.jsonl"
    AuditLog(path).append(tool="x")
    AuditLog(path).append(tool="y")   # a new process continues the same chain
    assert verify_file(path)[0]


def test_compact_prunes_json_and_marks_cuts():
    data = {"a": None, "b": "", "items": list(range(100)), "long": "z" * 5000, "keep": 1}
    out = json.loads(compact(json.dumps(data), max_chars=100_000))
    assert "a" not in out and "b" not in out and out["keep"] == 1
    assert len(out["items"]) == 26 and "omitted" in out["items"][-1]
    assert "chars omitted" in out["long"]
    assert "truncated" in compact("x" * 10_000, max_chars=100)


def test_usage_cost():
    from types import SimpleNamespace as NS
    u = Usage()
    u.add(NS(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=1_000_000,
             cache_creation_input_tokens=0), "claude-opus-5-5")
    assert round(u.cost_usd, 2) == round(4 + 2 + 0.2, 2)
    assert u.cache_hit_rate == 0.5
