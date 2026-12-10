"""Account-owned shopping state and checkout retry bindings."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

from kirana.agent import KiranaAgent, PendingWorkItem
from kirana.cloud_config import PersistenceConflict
from kirana.db import get_connection
from kirana.mcp_hub import CustomerMCPHub, KiranaMCPHub, customer_checkout_key
from kirana.storefront import ShopperSession, sanitize_order_confirmation


def load_shopper(db_path: Path, hub: KiranaMCPHub, customer_id: str) -> tuple[ShopperSession, int, str]:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            "SELECT state_json, version FROM customer_portal_state WHERE customer_id = ?", (customer_id,),
        ).fetchone()
    state = json.loads(row["state_json"]) if row else {}
    version = row["version"] if row else 0
    agent = KiranaAgent(hub=CustomerMCPHub(hub, customer_id), customer_id=customer_id)
    cart_cycle = state.get("cart_cycle") or secrets.token_urlsafe(24)
    agent.checkout_cycle_key = cart_cycle
    agent.checkout_cart_revision = version
    agent.state = state.get("agent_state", "COLLECTING")
    agent.cart = state.get("cart", {})
    agent.queue = [PendingWorkItem(**item) for item in state.get("queue", [])]
    if state.get("clarification"):
        agent.pending_clarification = PendingWorkItem(**state["clarification"])
    agent.pending_substitute = state.get("substitute")
    agent.pending_quote = state.get("quote")
    agent.pending_idempotency_key = state.get("pending_key")
    agent.last_idempotency_key = state.get("last_key")
    agent.last_order = state.get("last_order")
    session = ShopperSession(
        session_id=customer_id, agent=agent, messages=state.get("messages", []), bag_quote=state.get("bag_quote"),
        last_checkout_key=agent.last_idempotency_key, last_order=agent.last_order,
    )
    return session, version, cart_cycle


def save_shopper(
    db_path: Path, session: ShopperSession, version: int, *, unsettled_cycle: str | None = None,
) -> None:
    agent = session.agent
    state = {
        "cart": agent.cart,
        "cart_cycle": agent.checkout_cycle_key,
        "agent_state": agent.state,
        "queue": [asdict(item) for item in agent.queue],
        "clarification": asdict(agent.pending_clarification) if agent.pending_clarification else None,
        "substitute": agent.pending_substitute,
        "quote": agent.pending_quote,
        "pending_key": agent.pending_idempotency_key,
        "last_key": session.last_checkout_key,
        "last_order": session.last_order,
        "messages": session.messages[-32:],
        "bag_quote": session.bag_quote,
    }
    encoded = json.dumps(state, ensure_ascii=False)
    if len(encoded.encode()) > 256 * 1024:
        raise ValueError("Your bag or conversation is too large. Reset the conversation or remove items.")
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if unsettled_cycle:
            committed = conn.execute(
                "SELECT 1 FROM customer_orders WHERE customer_id = ? AND idempotency_key = ?",
                (agent.customer_id, customer_checkout_key(agent.customer_id, unsettled_cycle)),
            ).fetchone()
            if committed:
                raise PersistenceConflict("This bag was checked out concurrently. Refresh your bag before editing.")
        row = conn.execute(
            """INSERT INTO customer_portal_state (customer_id, state_json, version) VALUES (?, ?, 1)
               ON CONFLICT(customer_id) DO UPDATE SET state_json = excluded.state_json, version = version + 1
               WHERE version = ?""",
            (agent.customer_id, encoded, version),
        )
        if not row.rowcount:
            raise PersistenceConflict("The shopping state changed. Try again.")


def checkout_alias(db_path: Path, customer_id: str, retry_key: str, cart_cycle: str | None = None) -> str | None:
    request_id = hashlib.sha256(f"{customer_id}:{retry_key}".encode()).hexdigest()
    now = int(time.time())
    with closing(get_connection(db_path)) as conn:
        if cart_cycle is not None:
            conn.execute(
                """INSERT INTO customer_checkout_requests (request_id, customer_id, checkout_key, expires_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(request_id) DO UPDATE SET
                   checkout_key = excluded.checkout_key, expires_at = excluded.expires_at
                   WHERE customer_checkout_requests.expires_at <= ?""",
                (request_id, customer_id, cart_cycle, now + 7 * 86400, now),
            )
            # Prune in small batches to stay within the Firestore projection write limit.
            conn.execute(
                """DELETE FROM customer_checkout_requests WHERE request_id IN
                   (SELECT request_id FROM customer_checkout_requests WHERE expires_at <= ? LIMIT 20)""",
                (now,),
            )
        row = conn.execute(
            """SELECT checkout_key FROM customer_checkout_requests
               WHERE request_id = ? AND customer_id = ? AND expires_at > ?""", (request_id, customer_id, now),
        ).fetchone()
    return row["checkout_key"] if row else None


def order_history(db_path: Path, customer_id: str | None, offset: int = 0) -> list[dict[str, Any]]:
    fields = "order_id, status, total_amount, created_at"
    with closing(get_connection(db_path)) as conn:
        if customer_id is None:
            rows = conn.execute(
                f"SELECT {fields}, customer_id FROM customer_orders ORDER BY created_at DESC, order_id LIMIT 50 OFFSET ?",
                (offset,),
            )
        else:
            rows = conn.execute(
                f"SELECT {fields} FROM customer_orders WHERE customer_id = ? ORDER BY created_at DESC, order_id LIMIT 50 OFFSET ?",
                (customer_id, offset),
            )
        return [dict(row) for row in rows]


def read_order(db_path: Path, value: str, *, customer_id: str | None = None, by_retry_key: bool = False) -> dict[str, Any] | None:
    params: tuple[str, ...] = (value,)
    field = "order_id"
    if by_retry_key:
        if customer_id is None:
            raise ValueError("Checkout keys require a customer identity.")
        field = "idempotency_key"
        params = (customer_checkout_key(customer_id, value),)
    where = f"{field} = ?"
    if customer_id is not None:
        where += " AND customer_id = ?"
        params += (customer_id,)
    with closing(get_connection(db_path)) as conn:
        order = conn.execute(
            f"SELECT order_id, customer_id, status, total_amount, created_at FROM customer_orders WHERE {where}", params,
        ).fetchone()
        if order is None:
            return None
        items = conn.execute(
            """SELECT sku, product_name, quantity, unit_price, line_total FROM customer_order_items
               WHERE order_id = ? ORDER BY id""", (order["order_id"],),
        )
        result = {**dict(order), "items": [dict(row) for row in items], "currency": "INR"}
    if customer_id is not None:
        result.pop("customer_id")
    if by_retry_key:
        return sanitize_order_confirmation({**result, "ok": True, "already_processed": True})
    return result
