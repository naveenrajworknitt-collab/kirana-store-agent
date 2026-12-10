"""Export a saved supplier draft to a pending InvenTree purchase order."""

from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx

INVENTREE_ENV = ("KIRANA_INVENTREE_URL", "KIRANA_INVENTREE_TOKEN", "KIRANA_INVENTREE_SKU_MAP")
ORDERS = "/api/order/po/"
LINES = "/api/order/po-line/"
PENDING_STATUS = 10
DRAFT_STATUSES = ("draft", "draft_pending_approval")


class ExportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _settings(draft: sqlite3.Row) -> tuple[str, str, int, int]:
    url, token, mappings = (os.environ.get(key, "").strip() for key in INVENTREE_ENV)
    sku = draft["sku"]
    try:
        parsed = urlsplit(url)
        port = parsed.port
        valid_url = (
            parsed.scheme in ("http", "https") and parsed.hostname
            and parsed.username is None and not parsed.query and not parsed.fragment
            and (port is None or port > 0)
        )
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        valid_url = False
    if not valid_url or not token or any(not 33 <= ord(c) <= 126 for c in token):
        raise ExportError(
            "INVENTREE_CONFIG",
            f"To export {sku}, set a valid KIRANA_INVENTREE_URL and KIRANA_INVENTREE_TOKEN and restart Kirana.",
        )
    try:
        mapping = json.loads(mappings or "{}")[sku]
        company, part = mapping["company_id"], mapping["supplier_part_id"]
        if mapping["supplier_id"] == draft["supplier_id"] and all(
            type(value) is int and value > 0 for value in (company, part)
        ):
            return url.rstrip("/"), token, company, part
    except (ValueError, KeyError, TypeError):
        pass
    raise ExportError(
        "INVENTREE_MAPPING",
        f"Configure KIRANA_INVENTREE_SKU_MAP for {sku} and supplier {draft['supplier_id']}, then restart Kirana.",
    )


def _get(client: httpx.Client, path: str, label: str, **kwargs: Any) -> Any:
    try:
        response = client.get(path, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404 and label == "supplier part":
            return None
        status = exc.response.status_code
        raise ExportError(
            "INVENTREE_UNAVAILABLE",
            f"InvenTree {label} lookup returned HTTP {status}. Check the API URL, permissions and /api-doc/, then retry.",
        ) from None
    except (httpx.HTTPError, ValueError):
        raise ExportError(
            "INVENTREE_UNAVAILABLE",
            f"Could not read the InvenTree {label}. Check the connection and /api-doc/, then retry.",
        ) from None


def _find(client: httpx.Client, path: str, expected_reference: str, **filters: Any) -> dict | None:
    payload = _get(client, path, "reference", params={**filters, "limit": 100})
    rows = payload.get("results") if isinstance(payload, dict) and not payload.get("next") else payload
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ExportError(
            "INVENTREE_CONFLICT",
            f"Could not verify a unique InvenTree record for {expected_reference}. Check the records and API filters before retrying.",
        )
    matches = [row for row in rows if row.get("reference") == expected_reference]
    if len(matches) > 1:
        raise ExportError(
            "INVENTREE_CONFLICT",
            f"Multiple InvenTree records match {expected_reference}. Resolve the duplicates in InvenTree and retry.",
        )
    if path == LINES and not matches and rows:
        raise ExportError(
            "INVENTREE_CONFLICT",
            f"The InvenTree order already has an unrecognized line. Check its reference against {expected_reference} and retry.",
        )
    return matches[0] if matches else None


def _result(record: sqlite3.Row | None) -> dict[str, Any]:
    if record is None:
        return {}
    return {
        "inventree_reference": record["reference"],
        "inventree_order_id": record["order_id"],
        "inventree_line_id": record["line_id"],
        "inventree_quantity": record["quantity"],
    }


def _read_export(conn: sqlite3.Connection, draft_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM inventree_exports WHERE draft_id = ?", (draft_id,)).fetchone()


def _post(
    conn: sqlite3.Connection,
    record: sqlite3.Row,
    client: httpx.Client,
    path: str,
    payload: dict[str, Any],
) -> dict:
    # Claim the write before sending it, without holding a SQLite transaction across HTTP.
    # A concurrent caller or a caller after a crash can reconcile, but cannot submit it again.
    claimed = conn.execute(
        """
        UPDATE inventree_exports SET post_pending = 1
        WHERE draft_id = ? AND order_id IS ? AND line_id IS NULL AND post_pending = 0
          AND EXISTS (SELECT 1 FROM supplier_drafts WHERE draft_id = ? AND status IN (?, ?))
        """,
        (record["draft_id"], record["order_id"], record["draft_id"], *DRAFT_STATUSES),
    ).rowcount
    label = "purchase order" if path == ORDERS else "line item"
    if not claimed:
        raise ExportError(
            "INVENTREE_INCOMPLETE",
            f"Export of the {label} is in progress, awaiting confirmation, or the draft status changed. "
            f"Check InvenTree for {payload['reference']} and retry from the pending draft.",
        )

    rejection = None
    try:
        response = client.post(path, json=payload)
        if response.status_code == 201:
            result = response.json()
            if isinstance(result, dict):
                return result
        if response.status_code in (400, 401, 403, 404, 405, 422):
            rejection = f"HTTP {response.status_code}"
    except (httpx.ConnectError, httpx.ConnectTimeout):
        rejection = "connection unavailable before sending"
    except (httpx.HTTPError, ValueError):
        pass

    if rejection:
        conn.execute(
            "UPDATE inventree_exports SET post_pending = 0 WHERE draft_id = ? AND order_id IS ? AND line_id IS NULL",
            (record["draft_id"], record["order_id"]),
        )
        if path == ORDERS and rejection == "HTTP 400":
            message = (
                f"InvenTree rejected the purchase order for {payload['reference']}. Check its supplier and "
                "the Purchase Order Reference Pattern setting, then retry."
            )
        else:
            message = f"InvenTree rejected the {label} ({rejection}). Check permissions, supplier part and /api-doc/, then retry."
    else:
        message = (
            f"InvenTree did not confirm the {label}. Retry to look up {payload['reference']}. "
            "If it stays missing, check the InvenTree server before reconciling it manually."
        )
    raise ExportError("INVENTREE_INCOMPLETE", message)


def _remote_id(row: dict, reference: str, **expected: Any) -> int:
    pk = row.get("pk")
    if row.get("reference") == reference and type(pk) is int and pk > 0 and all(
        row.get(key) == value for key, value in expected.items()
    ):
        return pk
    raise ExportError(
        "INVENTREE_CONFLICT",
        f"InvenTree record {reference} has unexpected details. Check it in InvenTree and retry.",
    )


def _export(
    conn: sqlite3.Connection, draft: sqlite3.Row, record: sqlite3.Row | None
) -> dict[str, Any]:
    draft_id, sku = draft["draft_id"], draft["sku"]
    url, token, company, part = _settings(draft)
    if record and (url, company, part) != (record["server_url"], record["company_id"], record["supplier_part_id"]):
        raise ExportError(
            "INVENTREE_MAPPING",
            f"Restore the original InvenTree server and mapping for {sku} to resume this export.",
        )

    with httpx.Client(
        base_url=url, headers={"Authorization": f"Token {token}"},
        timeout=5.0, follow_redirects=False, trust_env=False,
    ) as client:
        supplier_part = _get(client, f"/api/company/part/{part}/", "supplier part")
        if not isinstance(supplier_part, dict) or (
            supplier_part.get("pk"), supplier_part.get("supplier")
        ) != (part, company):
            raise ExportError(
                "INVENTREE_MAPPING",
                f"Configure {sku} with an existing InvenTree supplier part linked to the mapped supplier company.",
            )

        reference = f"KIRANA-{draft_id}"
        if record is None:
            conn.execute(
                """
                INSERT OR IGNORE INTO inventree_exports
                    (draft_id, reference, server_url, company_id, supplier_part_id, quantity)
                SELECT draft_id, ?, ?, ?, ?, suggested_qty FROM supplier_drafts
                WHERE draft_id = ? AND status IN (?, ?) AND suggested_qty > 0
                """,
                (reference, url, company, part, draft_id, *DRAFT_STATUSES),
            )
            record = _read_export(conn, draft_id)
            if record is None:
                raise ExportError("DRAFT_NOT_PENDING", "Export requires a pending supplier draft with a positive quantity.")
            if (url, company, part) != (record["server_url"], record["company_id"], record["supplier_part_id"]):
                raise ExportError("INVENTREE_MAPPING", f"Restore the original InvenTree server and mapping for {sku}.")

        order = _find(client, ORDERS, reference, reference=reference)
        if order is None:
            if record["order_id"] is not None:
                raise ExportError("INVENTREE_CONFLICT", f"Restore InvenTree order {reference} before retrying.")
            order = _post(conn, record, client, ORDERS, {
                "reference": reference, "supplier": company, "description": f"Apna Kirana draft for {sku}",
            })
        order_id = _remote_id(order, reference, supplier=company, status=PENDING_STATUS)
        conn.execute(
            "UPDATE inventree_exports SET order_id = ?, post_pending = 0 WHERE draft_id = ? AND order_id IS NULL",
            (order_id, draft_id),
        )
        record = _read_export(conn, draft_id)
        if record["order_id"] != order_id:
            raise ExportError("INVENTREE_CONFLICT", f"The InvenTree ID for {reference} changed. Check the original order.")

        line_ref = f"{reference}-LINE"
        line = _find(client, LINES, line_ref, order=order_id)
        if line is None:
            line = _post(conn, record, client, LINES, {
                "order": order_id, "part": part, "quantity": record["quantity"],
                "reference": line_ref, "merge_items": False,
            })
        line_id = _remote_id(line, line_ref, order=order_id, part=part)
        try:
            quantity_matches = Decimal(str(line.get("quantity"))) == record["quantity"]
        except InvalidOperation:
            quantity_matches = False
        if not quantity_matches:
            raise ExportError("INVENTREE_CONFLICT", f"Check the quantity on InvenTree line {line_ref} before retrying.")

        conn.execute(
            "UPDATE inventree_exports SET line_id = ?, post_pending = 0 WHERE draft_id = ? AND line_id IS NULL",
            (line_id, draft_id),
        )
        return {"ok": True, **_result(_read_export(conn, draft_id)), "idempotent_replay": False}


def export_pending_draft(conn: sqlite3.Connection, draft_id: str) -> dict[str, Any]:
    draft = conn.execute("SELECT * FROM supplier_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
    if draft is None:
        return {"ok": False, "error": "UNKNOWN_DRAFT", "message": "Supplier draft was not found."}
    record = _read_export(conn, draft_id)
    if record and record["line_id"] is not None:
        return {"ok": True, **_result(record), "idempotent_replay": True}
    if draft["status"] not in DRAFT_STATUSES:
        return {"ok": False, "error": "DRAFT_NOT_PENDING", "message": "Export requires a pending supplier draft."}
    try:
        return _export(conn, draft, record)
    except ExportError as exc:
        return {"ok": False, "error": exc.code, "message": str(exc), **_result(_read_export(conn, draft_id))}
