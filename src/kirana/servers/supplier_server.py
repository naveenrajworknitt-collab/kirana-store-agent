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
from kirana.security import verify_scope_token

server = MCPServer("supplier_comms", log_level="WARNING")


def _get_drafts_dir() -> Path:
    env_dir = os.environ.get("KIRANA_DRAFTS_DIR", "").strip()
    return Path(env_dir) if env_dir else Path("data/supplier_drafts")


@server.tool(description="Generate a supplier restock message draft (saved to DB and file) for a low-stock SKU.")
def generate_restock_draft(
    sku: str,
    target_stock: int | None = None,
    scope_token: str | None = None,
) -> dict[str, Any]:
    """Create a pending supplier restock draft without auto-sending external messages."""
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
        desired = target_stock if target_stock is not None else max(threshold * 4, 20)
        suggested_qty = max(1, desired - current_stock)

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
