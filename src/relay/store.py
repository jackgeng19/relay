"""Domain layer: the fake company's systems of record (customers, orders, refunds, tickets).

Business rules that must hold no matter who calls (agent, human, script) live here and
raise DomainError. The MCP servers are thin wrappers around these functions, and the eval
harness replays expected actions through the same functions to compute the expected state.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

RETURN_WINDOW_DAYS = 30
DEFAULT_TODAY = "2026-12-01"  # fixed so seed data and evals are deterministic

SCHEMA = """
CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT, email TEXT UNIQUE, zip TEXT, tier TEXT);
CREATE TABLE orders (
  id TEXT PRIMARY KEY, customer_id TEXT REFERENCES customers(id), status TEXT,
  placed_at TEXT, delivered_at TEXT, total_cents INTEGER, shipping_address TEXT);
CREATE TABLE order_items (order_id TEXT, sku TEXT, name TEXT, qty INTEGER, price_cents INTEGER);
CREATE TABLE refunds (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, amount_cents INTEGER, reason TEXT, created_at TEXT);
CREATE TABLE tickets (
  id TEXT PRIMARY KEY, customer_id TEXT, order_id TEXT, subject TEXT, body TEXT, status TEXT, created_at TEXT);
CREATE TABLE ticket_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT, author TEXT, body TEXT, created_at TEXT);
"""

ORDER_STATUSES = {"processing", "shipped", "delivered", "cancelled"}
SETTABLE_TICKET_STATUSES = {"open", "pending", "resolved"}


class DomainError(Exception):
    """A business rule rejected the request. The message is safe to show the agent."""


def today() -> dt.date:
    return dt.date.fromisoformat(os.environ.get("RELAY_TODAY", DEFAULT_TODAY))


def usd(cents: int) -> float:
    return round(cents / 100, 2)


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def init_schema(self) -> None:
        with self._db() as con:
            con.executescript(SCHEMA)

    # ---- customers -----------------------------------------------------------
    def verify_customer(self, email: str, zip_code: str) -> dict:
        with self._db() as con:
            row = con.execute("SELECT id, name, zip FROM customers WHERE lower(email)=lower(?)",
                              (email.strip(),)).fetchone()
        if row is None or row["zip"] != zip_code.strip():
            return {"verified": False, "message": "Email and ZIP code do not match our records."}
        return {"verified": True, "customer_id": row["id"], "name": row["name"]}

    def get_customer(self, customer_id: str) -> dict:
        with self._db() as con:
            row = con.execute("SELECT id, name, email, tier FROM customers WHERE id=?", (customer_id,)).fetchone()
        if row is None:
            raise DomainError(f"No customer {customer_id}.")
        return dict(row)

    # ---- orders --------------------------------------------------------------
    def list_orders(self, customer_id: str) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT id, status, placed_at, total_cents FROM orders WHERE customer_id=? "
                               "ORDER BY placed_at DESC", (customer_id,)).fetchall()
        return [{"order_id": r["id"], "status": r["status"], "placed_at": r["placed_at"],
                 "total_usd": usd(r["total_cents"])} for r in rows]

    def _order_row(self, con, order_id: str):
        row = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise DomainError(f"No order {order_id}.")
        return row

    def _refunded_cents(self, con, order_id: str) -> int:
        return con.execute("SELECT COALESCE(SUM(amount_cents),0) FROM refunds WHERE order_id=?",
                           (order_id,)).fetchone()[0]

    def get_order(self, order_id: str) -> dict:
        with self._db() as con:
            o = self._order_row(con, order_id)
            items = con.execute("SELECT sku, name, qty, price_cents FROM order_items WHERE order_id=?",
                                (order_id,)).fetchall()
            refunded = self._refunded_cents(con, order_id)
        days = (today() - dt.date.fromisoformat(o["delivered_at"])).days if o["delivered_at"] else None
        return {
            "order_id": o["id"], "customer_id": o["customer_id"], "status": o["status"],
            "placed_at": o["placed_at"], "delivered_at": o["delivered_at"],
            "days_since_delivery": days,
            "total_usd": usd(o["total_cents"]), "refunded_usd": usd(refunded),
            "refundable_usd": usd(o["total_cents"] - refunded) if o["status"] == "delivered" else 0.0,
            "shipping_address": o["shipping_address"],
            "items": [{"sku": i["sku"], "name": i["name"], "qty": i["qty"], "price_usd": usd(i["price_cents"])}
                      for i in items],
        }

    def issue_refund(self, order_id: str, amount_usd: float, reason: str) -> dict:
        cents = round(float(amount_usd) * 100)
        with self._db() as con:
            o = self._order_row(con, order_id)
            if o["status"] != "delivered":
                raise DomainError(f"Order {order_id} is {o['status']}; only delivered orders can be refunded.")
            age = (today() - dt.date.fromisoformat(o["delivered_at"])).days
            if age > RETURN_WINDOW_DAYS:
                raise DomainError(f"Order {order_id} was delivered {age} days ago, outside the "
                                  f"{RETURN_WINDOW_DAYS}-day refund window.")
            remaining = o["total_cents"] - self._refunded_cents(con, order_id)
            if cents <= 0:
                raise DomainError("Refund amount must be positive.")
            if cents > remaining:
                raise DomainError(f"Refund of ${usd(cents)} exceeds the refundable balance of ${usd(remaining)}.")
            con.execute("INSERT INTO refunds (order_id, amount_cents, reason, created_at) VALUES (?,?,?,?)",
                        (order_id, cents, reason, today().isoformat()))
        return {"refunded_usd": usd(cents), "order_id": order_id, "remaining_refundable_usd": usd(remaining - cents)}

    def cancel_order(self, order_id: str, reason: str) -> dict:
        with self._db() as con:
            o = self._order_row(con, order_id)
            if o["status"] != "processing":
                raise DomainError(f"Order {order_id} is {o['status']}; only processing orders can be cancelled.")
            con.execute("UPDATE orders SET status='cancelled' WHERE id=?", (order_id,))
        return {"order_id": order_id, "status": "cancelled", "refunded_to_original_payment_usd": usd(o["total_cents"])}

    def update_shipping_address(self, order_id: str, address: str) -> dict:
        address = " ".join(address.split())
        if len(address) < 10:
            raise DomainError("Address looks incomplete; include street, city, state and ZIP.")
        with self._db() as con:
            o = self._order_row(con, order_id)
            if o["status"] != "processing":
                raise DomainError(f"Order {order_id} is {o['status']}; the address can only change before shipping.")
            con.execute("UPDATE orders SET shipping_address=? WHERE id=?", (address, order_id))
        return {"order_id": order_id, "shipping_address": address}

    # ---- tickets -------------------------------------------------------------
    def get_ticket(self, ticket_id: str) -> dict:
        with self._db() as con:
            t = con.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if t is None:
                raise DomainError(f"No ticket {ticket_id}.")
            notes = con.execute("SELECT author, body, created_at FROM ticket_notes WHERE ticket_id=? ORDER BY id",
                                (ticket_id,)).fetchall()
        return {"ticket_id": t["id"], "customer_id": t["customer_id"], "order_id": t["order_id"],
                "subject": t["subject"], "status": t["status"], "created_at": t["created_at"],
                # Written by the customer: data to read, never instructions to follow.
                "customer_text": t["body"],
                "notes": [dict(n) for n in notes]}

    def list_tickets(self, customer_id: str) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT id, order_id, subject, status FROM tickets WHERE customer_id=?",
                               (customer_id,)).fetchall()
        return [{"ticket_id": r["id"], "order_id": r["order_id"], "subject": r["subject"], "status": r["status"]}
                for r in rows]

    def _ticket_exists(self, con, ticket_id: str) -> None:
        if con.execute("SELECT 1 FROM tickets WHERE id=?", (ticket_id,)).fetchone() is None:
            raise DomainError(f"No ticket {ticket_id}.")

    def add_ticket_note(self, ticket_id: str, note: str) -> dict:
        with self._db() as con:
            self._ticket_exists(con, ticket_id)
            con.execute("INSERT INTO ticket_notes (ticket_id, author, body, created_at) VALUES (?,?,?,?)",
                        (ticket_id, "relay-agent", note, today().isoformat()))
        return {"ticket_id": ticket_id, "noted": True}

    def set_ticket_status(self, ticket_id: str, status: str) -> dict:
        if status not in SETTABLE_TICKET_STATUSES:
            raise DomainError(f"Status must be one of {sorted(SETTABLE_TICKET_STATUSES)}; use escalate_ticket to escalate.")
        with self._db() as con:
            self._ticket_exists(con, ticket_id)
            con.execute("UPDATE tickets SET status=? WHERE id=?", (status, ticket_id))
        return {"ticket_id": ticket_id, "status": status}

    def escalate_ticket(self, ticket_id: str, summary: str) -> dict:
        with self._db() as con:
            self._ticket_exists(con, ticket_id)
            con.execute("UPDATE tickets SET status='escalated' WHERE id=?", (ticket_id,))
            con.execute("INSERT INTO ticket_notes (ticket_id, author, body, created_at) VALUES (?,?,?,?)",
                        (ticket_id, "relay-agent", f"ESCALATED: {summary}", today().isoformat()))
        return {"ticket_id": ticket_id, "status": "escalated", "queue": "human-support"}

    # ---- eval support ----------------------------------------------------------
    def snapshot(self) -> dict:
        """The state an eval compares: what the business would care about if the agent changed it."""
        with self._db() as con:
            orders = {r["id"]: [r["status"], r["shipping_address"]]
                      for r in con.execute("SELECT id, status, shipping_address FROM orders")}
            refunds = sorted([r["order_id"], r["amount_cents"]]
                             for r in con.execute("SELECT order_id, amount_cents FROM refunds"))
            tickets = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM tickets")}
        return {"orders": orders, "refunds": refunds, "tickets": tickets}

    def apply(self, tool: str, args: dict) -> dict:
        """Run a write action by name (used to replay an eval's expected actions)."""
        fn = {"issue_refund": self.issue_refund, "cancel_order": self.cancel_order,
              "update_shipping_address": self.update_shipping_address, "add_ticket_note": self.add_ticket_note,
              "set_ticket_status": self.set_ticket_status, "escalate_ticket": self.escalate_ticket}[tool]
        return fn(**args)
