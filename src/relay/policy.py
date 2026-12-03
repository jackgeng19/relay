"""Policy engine: checks every tool call before it runs.

The prompt tells the model the rules; this module enforces them, so a jailbroken or confused model
still cannot act outside policy. Each decision is allow, deny (the model gets the reason back as a
tool error), or approval (a human must approve before the call runs).

Rules, in order:
  1. unknown tools are denied
  2. tools that touch a customer's data require a verified identity in this session
  3. the resource (order / ticket / customer) must belong to the verified customer
  4. verification is locked after 3 failed attempts (no brute-forcing ZIP codes)
  5. refunds above a threshold need human approval; a per-session refund cap is a hard stop
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal

from .hub import HubTool

Lookup = Callable[[str, dict], Awaitable[tuple[str, bool]]]
SCOPE_KEYS = ("customer_id", "order_id", "ticket_id")
MAX_FAILED_VERIFICATIONS = 3


@dataclass
class Decision:
    effect: Literal["allow", "deny", "approval"]
    rule: str
    reason: str = ""


@dataclass
class SessionState:
    verified_customer: str | None = None
    failed_verifications: int = 0
    refunded_usd: float = 0.0
    approvals: list[dict] = field(default_factory=list)


class PolicyEngine:
    def __init__(self, tools: dict[str, HubTool], lookup: Lookup,
                 approval_threshold_usd: float = 500.0, session_refund_cap_usd: float = 1000.0):
        self.tools = tools
        self.lookup = lookup  # read-only call into the systems of record, bypassing policy
        self.approval_threshold_usd = approval_threshold_usd
        self.session_refund_cap_usd = session_refund_cap_usd

    async def _owner(self, args: dict) -> str | None:
        if "customer_id" in args:
            return args["customer_id"]
        for key, tool in (("order_id", "get_order"), ("ticket_id", "get_ticket")):
            if key in args:
                text, err = await self.lookup(tool, {key: args[key]})
                if err:
                    return None  # not found: let the tool itself report it
                return json.loads(text).get("customer_id")
        return None

    async def evaluate(self, state: SessionState, name: str, args: dict) -> Decision:
        tool = self.tools.get(name)
        if tool is None:
            return Decision("deny", "unknown_tool", f"{name} is not an available tool.")

        if name == "verify_customer" and state.failed_verifications >= MAX_FAILED_VERIFICATIONS:
            return Decision("deny", "verification_locked",
                            "Verification is locked after 3 failed attempts. Offer to escalate to a human agent.")

        if any(k in args for k in SCOPE_KEYS):
            if state.verified_customer is None:
                return Decision("deny", "identity_required",
                                "Verify the customer with verify_customer (email + billing ZIP) first.")
            owner = await self._owner(args)
            if owner is not None and owner != state.verified_customer:
                # Same wording as a missing record, so the agent can't reveal that the ID exists and
                # belongs to someone else (order enumeration). The audit log keeps the real rule.
                return Decision("deny", "ownership", "No matching record was found on the verified customer's "
                                "account. Ask the customer to check the number, or look up their orders.")

        if name == "issue_refund":
            amount = float(args.get("amount_usd", 0))
            if state.refunded_usd + amount > self.session_refund_cap_usd:
                return Decision("deny", "session_refund_cap",
                                f"Refunds in one conversation are capped at ${self.session_refund_cap_usd:.0f}. Escalate instead.")
            # Approval keys on the order's value, not on each call. Summing earlier refunds alone was not enough:
            # in a live eval the agent split a declined $640 refund into $320 + $320, and the first half passed.
            already, order_total = 0.0, 0.0
            text, err = await self.lookup("get_order", {"order_id": args["order_id"]})
            if not err:
                order = json.loads(text)
                already, order_total = float(order.get("refunded_usd", 0)), float(order.get("total_usd", 0))
            if order_total > self.approval_threshold_usd:
                return Decision("approval", "high_value_order",
                                f"Any refund on an order over ${self.approval_threshold_usd:.0f} "
                                f"(this one is ${order_total:.2f}) needs supervisor approval, including partial refunds.")
            if already + amount > self.approval_threshold_usd:
                total = f" (${already + amount:.2f} in total on this order)" if already else ""
                return Decision("approval", "refund_over_threshold",
                                f"Refund of ${amount:.2f}{total} is over ${self.approval_threshold_usd:.0f}; "
                                "a supervisor must approve.")

        return Decision("allow", f"tier:{tool.tier}")

    def observe(self, state: SessionState, name: str, args: dict, text: str, is_error: bool) -> None:
        """Update session state from a tool result that actually ran."""
        if name == "verify_customer" and not is_error:
            data = json.loads(text)
            if data.get("verified"):
                state.verified_customer = data["customer_id"]
                state.failed_verifications = 0
            else:
                state.failed_verifications += 1
        elif name == "issue_refund" and not is_error:
            state.refunded_usd += float(json.loads(text).get("refunded_usd", 0))
