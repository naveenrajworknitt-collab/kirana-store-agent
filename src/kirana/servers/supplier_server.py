"""Supplier Communication MCP Server (low-stock restock drafts)."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from kirana.db import get_connection, log_audit
from kirana.inventree import export_pending_draft
from kirana.security import verify_scope_token

server = MCPServer("supplier_comms", log_level="WARNING")


def _get_drafts_dir() -> Path:
    env_dir = os.environ.get("KIRANA_DRAFTS_DIR", "").strip()
    return Path(env_dir) if env_dir else Path("data/supplier_drafts")


@server.tool(description="Export a saved supplier draft to a pending InvenTree purchase order.")
def export_draft_to_inventree(draft_id: str, scope_token: str | None = None) -> dict[str, Any]:
    """This owner capability is separate from ordinary supplier draft creation."""
    if not scope_token or not verify_scope_token(scope_token, "supplier:export"):
        return {"ok": False, "error": "UNAUTHORIZED_SCOPE", "message": "Missing or invalid supplier:export capability token."}
    with get_connection() as conn:
        result = export_pending_draft(conn, draft_id)
        log_audit(
            conn, "supplier_comms", "export_draft_to_inventree", "supplier:export",
            "ok" if result["ok"] else "failed",
            f"draft_id={draft_id} result={result.get('error', 'exported')}",
        )
    return result


@server.tool(
    description="Generate or reuse a supplier restock message draft (saved to DB and file) for a low-stock SKU."
)
def generate_restock_draft(
    sku: str,
    target_stock: int | None = None,
    suggested_qty_override: int | None = None,
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Create or reuse a pending supplier restock draft without auto-sending external messages."""
    with get_connection() as conn:
        if not scope_token or not verify_scope_token(scope_token, "supplier:draft"):
            log_audit(conn, "supplier_comms", "generate_restock_draft", "supplier:draft", "denied", "invalid_scope_token")
            return {
                "ok": False,
                "error": "UNAUTHORIZED_SCOPE",
                "message": "Missing or invalid supplier:draft capability token.",
            }

        row = conn.execute(
            """
            SELECT p.*, s.name AS supplier_name, s.contact AS supplier_contact
            FROM products p
            JOIN suppliers s ON p.supplier_id = s.supplier_id
            WHERE p.sku = ?;
            """,
            (sku,),
        ).fetchone()
        if row is None:
            log_audit(conn, "supplier_comms", "generate_restock_draft", "supplier:draft", "not_found", f"sku={sku}")
            return {"ok": False, "error": "UNKNOWN_SKU", "sku": sku}

        current_stock = int(row["stock_qty"])
        threshold = int(row["reorder_threshold"])
        if suggested_qty_override is not None and int(suggested_qty_override) > 0:
            suggested_qty = int(suggested_qty_override)
        else:
            desired = target_stock if target_stock is not None else max(threshold * 4, 20)
            suggested_qty = max(1, desired - current_stock)

        existing = conn.execute(
            """
            SELECT * FROM supplier_drafts
            WHERE sku = ?
              AND status IN ('draft', 'draft_pending_approval')
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            (sku,),
        ).fetchone()

        if existing is not None:
            draft_id = str(existing["draft_id"])
            draft_file = Path(str(existing["file_path"])) if existing["file_path"] else _get_drafts_dir() / f"{draft_id}_{sku}.md"
            message = (
                f"Namaste {row['supplier_name']} ({row['supplier_contact']}),\n"
                f"Kirana Store restock request for {row['name']} ({sku}):\n"
                f"- Current stock: {current_stock} {row['unit']}(s) (reorder threshold: {threshold})\n"
                f"- Requested restock quantity: {suggested_qty} {row['unit']}(s)\n"
                f"Please confirm delivery slot and wholesale invoice.\n"
                f"[Status: Draft awaiting shopkeeper send approval]"
            )
            drafts_dir = _get_drafts_dir()
            drafts_dir.mkdir(parents=True, exist_ok=True)
            draft_file.write_text(f"# Supplier Restock Draft {draft_id}\n\n{message}\n", encoding="utf-8")

            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE supplier_drafts
                    SET current_stock = ?, suggested_qty = ?, message = ?, file_path = ?
                    WHERE draft_id = ?;
                    """,
                    (current_stock, suggested_qty, message, str(draft_file), draft_id),
                )
                log_audit(
                    conn,
                    "supplier_comms",
                    "generate_restock_draft",
                    "supplier:draft",
                    "reused",
                    f"draft_id={draft_id} sku={sku} qty={suggested_qty}",
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

            return {
                "ok": True,
                "reused_existing": True,
                "draft_id": draft_id,
                "sku": sku,
                "product_name": row["name"],
                "supplier_id": row["supplier_id"],
                "supplier_name": row["supplier_name"],
                "supplier_contact": row["supplier_contact"],
                "current_stock": current_stock,
                "reorder_threshold": threshold,
                "suggested_qty": suggested_qty,
                "status": str(existing["status"]),
                "file_path": str(draft_file),
                "message": message,
            }

        draft_id = f"DRAFT-{uuid.uuid4().hex[:8].upper()}"
        created_at = datetime.now(timezone.utc).isoformat()
        message = (
            f"Namaste {row['supplier_name']} ({row['supplier_contact']}),\n"
            f"Kirana Store restock request for {row['name']} ({sku}):\n"
            f"- Current stock: {current_stock} {row['unit']}(s) (reorder threshold: {threshold})\n"
            f"- Requested restock quantity: {suggested_qty} {row['unit']}(s)\n"
            f"Please confirm delivery slot and wholesale invoice.\n"
            f"[Status: Draft awaiting shopkeeper send approval]"
        )

        drafts_dir = _get_drafts_dir()
        drafts_dir.mkdir(parents=True, exist_ok=True)
        draft_file = drafts_dir / f"{draft_id}_{sku}.md"
        draft_file.write_text(f"# Supplier Restock Draft {draft_id}\n\n{message}\n", encoding="utf-8")

        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                """
                INSERT INTO supplier_drafts (
                    draft_id, supplier_id, sku, product_name, current_stock,
                    suggested_qty, message, status, file_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'draft_pending_approval', ?, ?);
                """,
                (
                    draft_id,
                    row["supplier_id"],
                    sku,
                    row["name"],
                    current_stock,
                    suggested_qty,
                    message,
                    str(draft_file),
                    created_at,
                ),
            )
            log_audit(
                conn,
                "supplier_comms",
                "generate_restock_draft",
                "supplier:draft",
                "ok",
                f"draft_id={draft_id} sku={sku} qty={suggested_qty}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return {
        "ok": True,
        "reused_existing": False,
        "draft_id": draft_id,
        "sku": sku,
        "product_name": row["name"],
        "supplier_id": row["supplier_id"],
        "supplier_name": row["supplier_name"],
        "supplier_contact": row["supplier_contact"],
        "current_stock": current_stock,
        "reorder_threshold": threshold,
        "suggested_qty": suggested_qty,
        "status": "draft_pending_approval",
        "file_path": str(draft_file),
        "message": message,
    }


@server.tool(description="Mark a supplier restock draft as ordered (confirmed incoming inventory).")
def mark_order_placed(
    draft_id: str,
    ordered_qty: int | None = None,
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Transition a supplier draft from pending to ordered with confirmed incoming quantity."""
    with get_connection() as conn:
        if not scope_token or not verify_scope_token(scope_token, "supplier:draft"):
            log_audit(conn, "supplier_comms", "mark_order_placed", "supplier:draft", "denied", "invalid_scope_token")
            return {
                "ok": False,
                "error": "UNAUTHORIZED_SCOPE",
                "message": "Missing or invalid supplier:draft capability token.",
            }

        conn.execute("BEGIN IMMEDIATE;")
        try:
            row = conn.execute(
                "SELECT * FROM supplier_drafts WHERE draft_id = ?;",
                (draft_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                return {"ok": False, "error": "UNKNOWN_DRAFT", "draft_id": draft_id}

            if row["status"] == "received":
                conn.execute("ROLLBACK;")
                return {
                    "ok": False,
                    "error": "ALREADY_RECEIVED",
                    "draft_id": draft_id,
                }

            if row["status"] == "ordered":
                conn.execute("COMMIT;")
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "draft_id": draft_id,
                    "sku": row["sku"],
                    "status": "ordered",
                    "ordered_qty": int(row["ordered_qty"]),
                    "ordered_at": row["ordered_at"],
                }

            confirmed_qty = (
                int(ordered_qty)
                if ordered_qty is not None and int(ordered_qty) > 0
                else int(row["suggested_qty"])
            )
            ordered_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                UPDATE supplier_drafts
                SET status = 'ordered', ordered_qty = ?, ordered_at = ?
                WHERE draft_id = ?;
                """,
                (confirmed_qty, ordered_at, draft_id),
            )
            log_audit(
                conn,
                "supplier_comms",
                "mark_order_placed",
                "supplier:draft",
                "ok",
                f"draft_id={draft_id} sku={row['sku']} ordered_qty={confirmed_qty}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return {
        "ok": True,
        "idempotent_replay": False,
        "draft_id": draft_id,
        "sku": row["sku"],
        "product_name": row["product_name"],
        "status": "ordered",
        "ordered_qty": confirmed_qty,
        "ordered_at": ordered_at,
    }


@server.tool(
    description="Receive an ordered supplier delivery atomically into stock and record a restock movement."
)
def receive_supplier_order(
    draft_id: str,
    received_qty: int | None = None,
    idempotency_key: str | None = None,
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Complete a supplier order receipt idempotently inside a single SQLite transaction."""
    with get_connection() as conn:
        if not scope_token or not verify_scope_token(scope_token, "supplier:draft"):
            log_audit(conn, "supplier_comms", "receive_supplier_order", "supplier:draft", "denied", "invalid_scope_token")
            return {
                "ok": False,
                "error": "UNAUTHORIZED_SCOPE",
                "message": "Missing or invalid supplier:draft capability token.",
            }

        effective_key = (idempotency_key or "").strip() or f"receipt:{draft_id}"
        conn.execute("BEGIN IMMEDIATE;")
        try:
            existing_mov = conn.execute(
                "SELECT * FROM stock_movements WHERE idempotency_key = ?;",
                (effective_key,),
            ).fetchone()
            row = conn.execute(
                "SELECT * FROM supplier_drafts WHERE draft_id = ?;",
                (draft_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                return {"ok": False, "error": "UNKNOWN_DRAFT", "draft_id": draft_id}

            product = conn.execute(
                "SELECT * FROM products WHERE sku = ?;",
                (row["sku"],),
            ).fetchone()
            if product is None:
                conn.execute("ROLLBACK;")
                return {"ok": False, "error": "UNKNOWN_SKU", "sku": row["sku"]}

            current_stock = int(product["stock_qty"])
            if (
                existing_mov is not None
                or row["status"] == "received"
                or (row["receipt_idempotency_key"] and row["receipt_idempotency_key"] == effective_key)
            ):
                conn.execute("COMMIT;")
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "draft_id": draft_id,
                    "sku": row["sku"],
                    "status": "received",
                    "received_qty": int(row["received_qty"]),
                    "on_hand_before": current_stock,
                    "on_hand_after": current_stock,
                    "received_at": row["received_at"],
                }

            if row["status"] != "ordered":
                conn.execute("ROLLBACK;")
                return {
                    "ok": False,
                    "error": "ORDER_NOT_PLACED",
                    "draft_id": draft_id,
                    "status": row["status"],
                }

            qty_to_add = (
                int(received_qty)
                if received_qty is not None and int(received_qty) > 0
                else int(row["ordered_qty"] or row["suggested_qty"])
            )
            on_hand_after = current_stock + qty_to_add
            received_at = datetime.now(timezone.utc).isoformat()
            movement_id = f"MOV-{uuid.uuid4().hex[:8].upper()}"

            conn.execute(
                "UPDATE products SET stock_qty = ? WHERE sku = ?;",
                (on_hand_after, row["sku"]),
            )
            conn.execute(
                """
                UPDATE supplier_drafts
                SET status = 'received',
                    received_qty = ?,
                    received_at = ?,
                    receipt_idempotency_key = ?
                WHERE draft_id = ?;
                """,
                (qty_to_add, received_at, effective_key, draft_id),
            )
            conn.execute(
                """
                INSERT INTO stock_movements (
                    movement_id, sku, movement_type, qty_delta, stock_before, stock_after,
                    source_ref, notes, idempotency_key, created_at
                ) VALUES (?, ?, 'restock', ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    movement_id,
                    row["sku"],
                    qty_to_add,
                    current_stock,
                    on_hand_after,
                    draft_id,
                    "Supplier delivery received",
                    effective_key,
                    received_at,
                ),
            )
            log_audit(
                conn,
                "supplier_comms",
                "receive_supplier_order",
                "supplier:draft",
                "ok",
                f"draft_id={draft_id} sku={row['sku']} received={qty_to_add} on_hand={on_hand_after}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return {
        "ok": True,
        "idempotent_replay": False,
        "draft_id": draft_id,
        "movement_id": movement_id,
        "sku": row["sku"],
        "product_name": row["product_name"],
        "status": "received",
        "received_qty": qty_to_add,
        "on_hand_before": current_stock,
        "on_hand_after": on_hand_after,
        "received_at": received_at,
    }


@server.tool(description="List all generated supplier restock drafts.")
def list_restock_drafts() -> dict[str, Any]:
    """Return persisted supplier restock drafts."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM supplier_drafts ORDER BY created_at DESC;").fetchall()
        log_audit(conn, "supplier_comms", "list_restock_drafts", "supplier:read", "ok", f"count={len(rows)}")
    return {"drafts": [dict(r) for r in rows]}


@server.resource("kirana://supplier/drafts", mime_type="application/json")
def supplier_drafts_resource() -> str:
    """Expose supplier drafts as an MCP resource."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM supplier_drafts ORDER BY created_at DESC;").fetchall()
    return json.dumps([dict(r) for r in rows], indent=2)


if __name__ == "__main__":
    server.run(transport="stdio")
