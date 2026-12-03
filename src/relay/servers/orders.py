"""MCP server: customer identity and orders (the "commerce" system).

Run standalone over stdio:  RELAY_DB=relay.db python -m relay.servers.orders

Tool annotations follow the MCP spec (readOnlyHint / destructiveHint); Relay's policy engine
reads them to decide each tool's risk tier, so a new tool is classified where it is defined.
"""
from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ..store import DomainError, Store

READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)


def _run(fn, *args):
    try:
        return fn(*args)
    except DomainError as e:
        raise ToolError(str(e)) from e


def build(store: Store) -> MCPServer:
    srv = MCPServer("relay-orders", instructions="Customer identity and order management for Northwind Outfitters.")

    @srv.tool(annotations=READ)
    def verify_customer(email: str, zip_code: str) -> dict:
        """Verify a customer's identity with the email on the account and the billing ZIP code.
        Must succeed before any account-specific information is shared or changed."""
        return _run(store.verify_customer, email, zip_code)

    @srv.tool(annotations=READ)
    def get_customer(customer_id: str) -> dict:
        """Get a verified customer's profile (name, email, membership tier)."""
        return _run(store.get_customer, customer_id)

    @srv.tool(annotations=READ)
    def list_orders(customer_id: str) -> dict:
        """List a verified customer's orders, newest first."""
        return {"orders": _run(store.list_orders, customer_id)}

    @srv.tool(annotations=READ)
    def get_order(order_id: str) -> dict:
        """Get one order: status, dates, days since delivery, items, amounts refunded and still refundable."""
        return _run(store.get_order, order_id)

    @srv.tool(annotations=DESTRUCTIVE)
    def issue_refund(order_id: str, amount_usd: float, reason: str) -> dict:
        """Refund a delivered order to its original payment method. Cannot be undone.
        amount_usd may be partial but not more than the refundable balance."""
        return _run(store.issue_refund, order_id, amount_usd, reason)

    @srv.tool(annotations=DESTRUCTIVE)
    def cancel_order(order_id: str, reason: str) -> dict:
        """Cancel an order that is still processing; refunds the full total automatically. Cannot be undone."""
        return _run(store.cancel_order, order_id, reason)

    @srv.tool(annotations=WRITE)
    def update_shipping_address(order_id: str, address: str) -> dict:
        """Change the shipping address of an order that has not shipped yet."""
        return _run(store.update_shipping_address, order_id, address)

    return srv


def main() -> None:
    build(Store(os.environ["RELAY_DB"])).run("stdio")


if __name__ == "__main__":
    main()
