"""Neighborhood Kirana Checkout Counter Web UI (Starlette + Uvicorn)."""

from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from kirana.agent import KiranaAgent
from kirana.db import get_connection, seed_database
from kirana.mcp_hub import KiranaMCPHub

_SIZE_RE = re.compile(r"\b(\d+(?:\.\d+)?\s*(?:ml|l|g|kg))\b", re.IGNORECASE)


def _extract_size(name: str, unit: str) -> str:
    match = _SIZE_RE.search(name)
    if match:
        return match.group(1)
    return unit


def _serialize_clarification(agent: KiranaAgent) -> dict[str, Any] | None:
    pending = agent.pending_clarification
    if pending is None or agent.state != "AWAITING_CLARIFICATION":
        return None
    options: list[dict[str, Any]] = []
    for cand in pending.candidates:
        size = _extract_size(cand["name"], cand["unit"])
        options.append(
            {
                "sku": cand["sku"],
                "name": cand["name"],
                "size": size,
                "unit": cand["unit"],
                "unit_price": float(cand["unit_price"]),
                "stock_qty": int(cand["stock_qty"]),
                "in_stock": int(cand["stock_qty"]) > 0,
                "reply_value": cand["name"],
            }
        )
    return {
        "kind": pending.clarify_kind,
        "product_hint": pending.product_hint,
        "options": options,
    }


def _serialize_substitute(agent: KiranaAgent) -> dict[str, Any] | None:
    sub = agent.pending_substitute
    if sub is None or agent.state != "AWAITING_SUBSTITUTE":
        return None
    alternatives: list[dict[str, Any]] = []
    for alt in sub.get("alternatives", []):
        alternatives.append(
            {
                "sku": alt["sku"],
                "name": alt["name"],
                "size": _extract_size(alt["name"], alt["unit"]),
                "unit": alt["unit"],
                "unit_price": float(alt["unit_price"]),
                "stock_qty": int(alt["stock_qty"]),
                "in_stock": int(alt["stock_qty"]) > 0,
            }
        )
    return {
        "requested_sku": sub["requested_sku"],
        "requested_name": sub["requested_name"],
        "substitute_sku": sub["substitute_sku"],
        "substitute_name": sub["substitute_name"],
        "substitute_size": _extract_size(sub["substitute_name"], sub["substitute_unit"]),
        "substitute_unit": sub["substitute_unit"],
        "substitute_price": float(sub["substitute_price"]),
        "substitute_stock": int(sub["substitute_stock"]),
        "quantity": int(sub["quantity"]),
        "alternatives": alternatives,
    }


def _load_customer_context(db_path: Path, customer_id: str) -> dict[str, Any]:
    with get_connection(db_path) as conn:
        cust = conn.execute(
            "SELECT customer_id, name, phone FROM customers WHERE customer_id = ?;",
            (customer_id,),
        ).fetchone()
        past_rows = conn.execute(
            """
            SELECT co.order_id, co.created_at, coi.sku, coi.product_name, coi.quantity,
                   p.unit, p.unit_price, p.stock_qty, p.category
            FROM customer_orders co
            JOIN customer_order_items coi ON co.order_id = coi.order_id
            JOIN products p ON coi.sku = p.sku
            WHERE co.customer_id = ? AND co.status = 'completed'
            ORDER BY co.created_at DESC, coi.id ASC;
            """,
            (customer_id,),
        ).fetchall()

    past_items = [
        {
            "order_id": r["order_id"],
            "sku": r["sku"],
            "name": r["product_name"],
            "size": _extract_size(r["product_name"], r["unit"]),
            "category": r["category"],
            "quantity": int(r["quantity"]),
            "unit_price": float(r["unit_price"]),
            "stock_qty": int(r["stock_qty"]),
            "sold_out": int(r["stock_qty"]) == 0,
        }
        for r in past_rows
    ]
    return {
        "customer_id": customer_id,
        "name": cust["name"] if cust else customer_id,
        "past_purchases": past_items,
    }


_HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Kirana Store Agent — Checkout Counter</title>
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%23064E3B'%3E%3Crect width='24' height='24' rx='5'/%3E%3Cpath d='M5 9l1-4h12l1 4v10H5V9z' fill='%23FAF7F0'/%3E%3C/svg%3E" />
  <style>
    :root {
      --bg: #FAF7F0;
      --surface: #FFFDF8;
      --surface-alt: #F2ECE0;
      --ink: #14241E;
      --muted: #4B5D55;
      --primary: #064E3B;
      --primary-hover: #047857;
      --primary-soft: #E6F4EE;
      --accent: #B45309;
      --accent-soft: #FEF3C7;
      --danger: #B91C1C;
      --danger-soft: #FEE2E2;
      --border: #D8D0C1;
      --dash: #9A8F7C;
      --ring: #059669;
      --shadow: 0 1px 3px rgba(20, 36, 30, 0.08), 0 8px 24px rgba(20, 36, 30, 0.06);
    }

    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    html { scroll-padding-bottom: 110px; }
    body {
      margin: 0;
      font-family: 'Nunito Sans', 'Rubik', system-ui, -apple-system, 'Segoe UI', sans-serif;
      background: var(--bg);
      color: var(--ink);
      line-height: 1.45;
    }

    .sr-only {
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }

    :focus-visible {
      outline: 3px solid var(--ring);
      outline-offset: 2px;
    }

    header.counter-header {
      background: var(--primary);
      color: #FAF7F0;
      padding: 12px 20px;
      border-bottom: 3px solid #04382A;
    }
    .header-inner {
      max-width: 1320px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .brand-icon {
      width: 36px;
      height: 36px;
      border-radius: 8px;
      background: rgba(255, 253, 248, 0.14);
      display: grid;
      place-items: center;
      flex-shrink: 0;
    }
    .brand h1 {
      margin: 0;
      font-size: 1.15rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .brand-sub {
      font-size: 0.78rem;
      color: #CBE7DA;
    }
    .header-actions {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }
    .customer-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: rgba(255, 253, 248, 0.14);
      color: #FFFDF8;
      padding: 6px 10px;
      border-radius: 999px;
      font-size: 0.8rem;
      border: 1px solid rgba(255, 253, 248, 0.22);
    }

    main.counter-grid {
      max-width: 1320px;
      margin: 0 auto;
      padding: 16px 20px 28px;
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.95fr);
      gap: 18px;
      align-items: start;
    }

    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      box-shadow: var(--shadow);
      padding: 16px;
      min-width: 0;
      max-width: 100%;
    }

    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 12px;
    }
    .panel-title {
      margin: 0;
      font-size: 1rem;
      font-weight: 700;
      color: var(--primary);
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 0.73rem;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 999px;
      letter-spacing: 0.01em;
      white-space: nowrap;
    }
    .badge-green { background: var(--primary-soft); color: var(--primary); border: 1px solid #A7F3D0; }
    .badge-amber { background: var(--accent-soft); color: #92400E; border: 1px solid #FCD34D; }
    .badge-red { background: var(--danger-soft); color: var(--danger); border: 1px solid #FCA5A5; }
    .badge-neutral { background: var(--surface-alt); color: var(--ink); border: 1px solid var(--border); }

    button {
      font-family: inherit;
      cursor: pointer;
      transition: background-color 160ms ease, border-color 160ms ease, opacity 160ms ease;
    }
    button:disabled {
      opacity: 0.58;
      cursor: not-allowed;
    }
    .btn-primary {
      background: var(--primary);
      color: #FFFDF8;
      border: 1px solid var(--primary);
      border-radius: 8px;
      padding: 10px 16px;
      min-height: 44px;
      font-weight: 700;
      font-size: 0.92rem;
    }
    .btn-primary:hover:not(:disabled) { background: var(--primary-hover); }
    .btn-secondary {
      background: var(--surface);
      color: var(--primary);
      border: 1px solid var(--primary);
      border-radius: 8px;
      padding: 8px 12px;
      min-height: 40px;
      font-weight: 600;
      font-size: 0.85rem;
    }
    .btn-secondary:hover:not(:disabled) { background: var(--primary-soft); }
    .btn-header {
      background: #FFFDF8;
      color: var(--primary);
      border: 1px solid #FFFDF8;
      border-radius: 8px;
      padding: 8px 12px;
      min-height: 40px;
      font-weight: 700;
      font-size: 0.84rem;
    }
    .btn-header:hover:not(:disabled) { background: #E6F4EE; }

    /* Sample Hinglish order bar */
    .sample-box {
      background: var(--surface-alt);
      border: 1px dashed var(--dash);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .sample-label {
      font-size: 0.78rem;
      font-weight: 700;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .sample-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .sample-btn {
      text-align: left;
      background: var(--surface);
      color: var(--ink);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 12px;
      min-height: 44px;
      font-size: 0.86rem;
      font-weight: 600;
      flex: 1 1 240px;
    }
    .sample-btn:hover:not(:disabled) {
      border-color: var(--primary);
      background: var(--primary-soft);
    }

    /* Chat log */
    .chat-log {
      min-height: 300px;
      max-height: 410px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 10px;
      padding: 4px 2px 8px;
    }
    .msg {
      padding: 10px 13px;
      border-radius: 10px;
      white-space: pre-wrap;
      font-size: 0.92rem;
      max-width: 90%;
    }
    .msg.user {
      background: var(--primary);
      color: #FFFDF8;
      align-self: flex-end;
      border-bottom-right-radius: 3px;
    }
    .msg.bot {
      background: var(--surface-alt);
      color: var(--ink);
      border: 1px solid var(--border);
      align-self: flex-start;
      border-bottom-left-radius: 3px;
    }
    .msg.pending {
      background: var(--primary-soft);
      border: 1px dashed var(--primary);
      color: var(--primary);
      align-self: flex-start;
    }
    .msg-meta {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      margin-bottom: 4px;
      font-size: 0.72rem;
      color: var(--muted);
      font-weight: 700;
    }

    /* Clarification & substitute choice cards */
    .choice-tray {
      margin-top: 10px;
      padding: 12px;
      border-radius: 10px;
      background: var(--primary-soft);
      border: 1px solid #A7F3D0;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .choice-tray.sub-tray {
      background: #FFFBEB;
      border-color: #FCD34D;
    }
    .choice-title {
      font-size: 0.84rem;
      font-weight: 700;
      color: var(--primary);
    }
    .choice-tray.sub-tray .choice-title { color: #92400E; }
    .options-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 8px;
    }
    .option-card {
      text-align: left;
      background: var(--surface);
      color: var(--ink);
      border: 1.5px solid var(--primary);
      border-radius: 8px;
      padding: 10px 12px;
      min-height: 44px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .option-card:hover:not(:disabled) {
      background: #D1FAE5;
    }
    .option-card-head {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 8px;
      font-weight: 700;
      font-size: 0.9rem;
    }
    .option-card-meta {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      font-size: 0.78rem;
      color: var(--muted);
    }
    .sub-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 4px;
    }

    /* Waiting & Error banners */
    .status-line {
      min-height: 22px;
      margin-top: 8px;
      font-size: 0.82rem;
      font-weight: 600;
      color: var(--primary);
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .pulse-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: var(--primary);
      animation: pulse 1.2s ease-in-out infinite;
      flex-shrink: 0;
    }
    @keyframes pulse {
      0%, 100% { opacity: 0.35; transform: scale(0.9); }
      50% { opacity: 1; transform: scale(1.15); }
    }
    @media (prefers-reduced-motion: reduce) {
      .pulse-dot { animation: none; }
      button { transition: none; }
    }

    .error-banner {
      margin-top: 8px;
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--danger-soft);
      border: 1px solid #FCA5A5;
      color: var(--danger);
      font-size: 0.84rem;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    form.composer {
      margin-top: 10px;
      display: flex;
      gap: 8px;
    }
    form.composer input[type="text"] {
      flex: 1;
      min-width: 0;
      min-height: 44px;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1.5px solid var(--border);
      background: var(--surface);
      color: var(--ink);
      font-family: inherit;
      font-size: 0.94rem;
    }
    form.composer input[type="text"]:focus {
      border-color: var(--primary);
    }

    /* Expandable Tool Activity */
    details.tool-activity {
      margin-top: 14px;
      border: 1px solid var(--border);
      border-radius: 10px;
      background: var(--surface-alt);
      padding: 10px 12px;
    }
    details.tool-activity summary {
      cursor: pointer;
      font-weight: 700;
      font-size: 0.88rem;
      color: var(--primary);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      list-style: none;
    }
    details.tool-activity summary::-webkit-details-marker { display: none; }
    .trace-list {
      margin-top: 10px;
      max-height: 240px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 6px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.76rem;
    }
    .trace-item {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      overflow-wrap: anywhere;
      word-break: break-word;
    }

    /* Right column: Receipt & Shelf */
    .right-stack {
      display: flex;
      flex-direction: column;
      gap: 16px;
      min-width: 0;
      max-width: 100%;
    }
    .receipt-paper {
      background: var(--surface);
      border: 1px solid var(--border);
      border-top: 5px solid var(--primary);
      border-radius: 12px;
      box-shadow: var(--shadow);
      padding: 16px;
      min-width: 0;
      max-width: 100%;
    }
    .receipt-header {
      border-bottom: 1.5px dashed var(--dash);
      padding-bottom: 10px;
      margin-bottom: 12px;
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }
    .receipt-store {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.78rem;
      color: var(--muted);
    }
    .receipt-lines {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.88rem;
      font-variant-numeric: tabular-nums;
    }
    .receipt-lines th {
      text-align: left;
      font-size: 0.74rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
      padding: 0 4px 6px;
      border-bottom: 1px dashed var(--dash);
    }
    .receipt-lines td {
      padding: 7px 4px;
      border-bottom: 1px solid #EDE6D8;
      vertical-align: top;
    }
    .num {
      text-align: right;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .receipt-total-row {
      margin-top: 10px;
      padding-top: 10px;
      border-top: 2px dashed var(--dash);
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      font-weight: 700;
      font-size: 1.08rem;
      color: var(--primary);
    }
    .receipt-total-amount {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 1.35rem;
      font-variant-numeric: tabular-nums;
    }
    .receipt-actions {
      margin-top: 12px;
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }

    .draft-card {
      margin-top: 12px;
      padding: 12px;
      border-radius: 10px;
      background: #FFFBEB;
      border: 1px solid #FCD34D;
    }
    .draft-message {
      margin: 8px 0 0;
      padding: 8px 10px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.76rem;
    }

    .shelf-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.83rem;
      font-variant-numeric: tabular-nums;
    }
    .shelf-table th {
      text-align: left;
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
      padding: 6px 6px;
      border-bottom: 1px solid var(--border);
    }
    .shelf-table td {
      padding: 7px 6px;
      border-bottom: 1px solid #EDE6D8;
    }
    .past-row {
      background: #FAF5E8;
    }

    /* Mobile sticky total & next action bar */
    .mobile-sticky-bar {
      display: none;
    }

    @media (max-width: 959px) {
      main.counter-grid {
        grid-template-columns: minmax(0, 1fr);
        padding: 12px 12px 96px;
        gap: 14px;
      }
      .customer-pill {
        max-width: 100%;
        flex-wrap: wrap;
        border-radius: 12px;
      }
      .receipt-lines th, .receipt-lines td, .shelf-table th, .shelf-table td {
        padding: 6px 4px;
        font-size: 0.8rem;
      }
      .chat-log {
        min-height: 220px;
        max-height: 320px;
      }
      .mobile-sticky-bar {
        position: sticky;
        bottom: 0;
        z-index: 20;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 10px;
        background: var(--primary);
        color: #FFFDF8;
        padding: 10px 14px calc(10px + env(safe-area-inset-bottom));
        border-top: 2px solid #04382A;
        box-shadow: 0 -4px 16px rgba(20, 36, 30, 0.16);
      }
      .mobile-sticky-total {
        display: flex;
        flex-direction: column;
        min-width: 0;
      }
      .mobile-sticky-total small {
        color: #CBE7DA;
        font-size: 0.72rem;
      }
      .mobile-sticky-total strong {
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
        font-size: 1.05rem;
      }
      .mobile-next-btn {
        background: #FFFDF8;
        color: var(--primary);
        border: none;
        border-radius: 8px;
        padding: 10px 14px;
        min-height: 44px;
        font-weight: 700;
        font-size: 0.88rem;
        white-space: nowrap;
      }
    }
  </style>
</head>
<body>
  <header class="counter-header">
    <div class="header-inner">
      <div class="brand">
        <div class="brand-icon" aria-hidden="true">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 9l1-5h16l1 5" />
            <path d="M4 9v11h16V9" />
            <path d="M9 20v-6h6v6" />
          </svg>
        </div>
        <div>
          <h1>Kirana Store Checkout Counter</h1>
          <div class="brand-sub">4 Local MCP Servers &middot; SQLite Atomic Billing &middot; Ollama qwen2.5:7b</div>
        </div>
      </div>
      <div class="header-actions">
        <span id="customerPill" class="customer-pill">Loading customer context...</span>
        <button id="resetBtn" type="button" class="btn-header" onclick="resetDemo()">Reset Counter</button>
      </div>
    </div>
  </header>

  <main class="counter-grid">
    <!-- Left column: Conversation & Tool Activity -->
    <section class="panel" aria-labelledby="chatHeading">
      <div class="panel-head">
        <h2 id="chatHeading" class="panel-title">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
          </svg>
          Customer Counter
        </h2>
        <span id="stateBadge" class="badge badge-green">COLLECTING</span>
      </div>

      <div class="sample-box">
        <div class="sample-label">Judge Demo &mdash; Click to fill sample Hinglish order</div>
        <div class="sample-row">
          <button id="sampleOrderBtn" type="button" class="sample-btn" onclick="fillSampleOrder()">Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha.</button>
        </div>
      </div>

      <div id="chatLog" class="chat-log" role="log" aria-live="polite" aria-label="Conversation history"></div>

      <div id="choiceRegion" aria-live="polite"></div>

      <div id="waitingStatus" class="status-line" role="status" aria-live="polite"></div>
      <div id="errorBanner" class="error-banner" role="alert" hidden>
        <span id="errorText"></span>
        <button id="retryBtn" type="button" class="btn-secondary" onclick="retryLastMessage()">Retry</button>
      </div>

      <form class="composer" onsubmit="handleSubmit(event)">
        <label for="msgInput" class="sr-only">Type Hinglish order or reply</label>
        <input id="msgInput" type="text" placeholder="Type Hinglish order or reply (e.g. 2 Maggi, 500ml, haan confirm kar do)..." autocomplete="off" />
        <button id="sendBtn" class="btn-primary" type="submit">Send</button>
      </form>

      <details id="toolActivityPanel" class="tool-activity">
        <summary>
          <span>Tool activity</span>
          <span id="toolCountBadge" class="badge badge-neutral">0 MCP calls</span>
        </summary>
        <div id="discoveredSummary" style="margin-top:8px; font-size:0.78rem; color:var(--muted);"></div>
        <div id="traceList" class="trace-list"></div>
      </details>
    </section>

    <!-- Right column: Live Receipt & Shelf -->
    <aside class="right-stack" aria-label="Live receipt and shelf inventory">
      <section class="receipt-paper" aria-labelledby="receiptHeading">
        <div class="receipt-header">
          <div>
            <h2 id="receiptHeading" class="panel-title">Live Checkout Receipt</h2>
            <div id="receiptSub" class="receipt-store">KIRANA STORE &middot; STORED PRICES (INR)</div>
          </div>
          <span id="receiptStatusBadge" class="badge badge-neutral">NO QUOTE YET</span>
        </div>

        <div id="receiptBody"></div>
        <div id="draftsContainer"></div>
      </section>

      <section class="panel" aria-labelledby="shelfHeading">
        <div class="panel-head">
          <h2 id="shelfHeading" class="panel-title">Store Shelf &amp; Past Purchase</h2>
          <span class="badge badge-neutral">SQLite Live</span>
        </div>
        <div id="pastPurchaseBanner" style="margin-bottom:10px;"></div>
        <div style="overflow-x:auto;">
          <table class="shelf-table">
            <thead>
              <tr><th>Product</th><th class="num">Price</th><th class="num">Stock</th><th>Status</th></tr>
            </thead>
            <tbody id="invBody"></tbody>
          </table>
        </div>
      </section>
    </aside>
  </main>

  <div id="mobileStickyBar" class="mobile-sticky-bar" aria-label="Checkout summary bar">
    <div class="mobile-sticky-total">
      <small id="mobileStateLabel">Counter ready</small>
      <strong id="mobileTotalLabel">&#8377;0.00</strong>
    </div>
    <button id="mobileNextBtn" type="button" class="mobile-next-btn" onclick="handleMobileNext()">Enter Order</button>
  </div>

  <script>
    const SAMPLE_ORDER = "Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha.";
    const chatLog = document.getElementById('chatLog');
    const msgInput = document.getElementById('msgInput');
    const sendBtn = document.getElementById('sendBtn');
    const resetBtn = document.getElementById('resetBtn');
    const sampleOrderBtn = document.getElementById('sampleOrderBtn');
    const choiceRegion = document.getElementById('choiceRegion');
    const waitingStatus = document.getElementById('waitingStatus');
    const errorBanner = document.getElementById('errorBanner');
    const errorText = document.getElementById('errorText');
    const stateBadge = document.getElementById('stateBadge');
    const receiptStatusBadge = document.getElementById('receiptStatusBadge');
    const receiptSub = document.getElementById('receiptSub');
    const receiptBody = document.getElementById('receiptBody');
    const draftsContainer = document.getElementById('draftsContainer');
    const invBody = document.getElementById('invBody');
    const pastPurchaseBanner = document.getElementById('pastPurchaseBanner');
    const customerPill = document.getElementById('customerPill');
    const traceList = document.getElementById('traceList');
    const toolCountBadge = document.getElementById('toolCountBadge');
    const discoveredSummary = document.getElementById('discoveredSummary');
    const mobileStateLabel = document.getElementById('mobileStateLabel');
    const mobileTotalLabel = document.getElementById('mobileTotalLabel');
    const mobileNextBtn = document.getElementById('mobileNextBtn');

    let isBusy = false;
    let lastFailedMessage = '';
    let latestState = null;

    function formatINR(val) {
      return '\u20B9' + Number(val || 0).toFixed(2);
    }

    function escapeHtml(str) {
      return String(str ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function addMsg(text, cls, metaLabel) {
      const div = document.createElement('div');
      div.className = 'msg ' + cls;
      if (metaLabel) {
        const meta = document.createElement('div');
        meta.className = 'msg-meta';
        meta.textContent = metaLabel;
        div.appendChild(meta);
      }
      const body = document.createElement('div');
      body.textContent = text;
      div.appendChild(body);
      chatLog.appendChild(div);
      chatLog.scrollTop = chatLog.scrollHeight;
      return div;
    }

    function setBusy(busy, label) {
      isBusy = busy;
      sendBtn.disabled = busy;
      resetBtn.disabled = busy;
      sampleOrderBtn.disabled = busy;
      mobileNextBtn.disabled = busy;
      document.querySelectorAll('.choice-tray button, .receipt-actions button').forEach(b => {
        b.disabled = busy;
      });
      if (busy) {
        waitingStatus.innerHTML = '<span class="pulse-dot" aria-hidden="true"></span><span>' + escapeHtml(label || 'Waiting for local Ollama (qwen2.5:7b) & MCP servers...') + '</span>';
      } else {
        waitingStatus.textContent = '';
      }
    }

    function showError(msg, failedMsg) {
      lastFailedMessage = failedMsg || '';
      errorText.textContent = msg;
      errorBanner.hidden = false;
    }

    function clearError() {
      lastFailedMessage = '';
      errorBanner.hidden = true;
      errorText.textContent = '';
    }

    function fillSampleOrder() {
      msgInput.value = SAMPLE_ORDER;
      msgInput.focus();
    }

    function renderChoiceRegion(data) {
      choiceRegion.innerHTML = '';
      if (data.clarification && data.clarification.options && data.clarification.options.length) {
        const tray = document.createElement('div');
        tray.className = 'choice-tray';
        const title = document.createElement('div');
        title.className = 'choice-title';
        title.textContent = 'Select an available option (submits as your reply):';
        tray.appendChild(title);

        const grid = document.createElement('div');
        grid.className = 'options-grid';
        data.clarification.options.forEach(opt => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'option-card';
          const stockBadge = opt.in_stock
            ? `<span class="badge badge-green">${opt.stock_qty} in stock</span>`
            : `<span class="badge badge-red">SOLD OUT</span>`;
          btn.innerHTML = `
            <div class="option-card-head">
              <span>${escapeHtml(opt.name)}</span>
              <span>${formatINR(opt.unit_price)}</span>
            </div>
            <div class="option-card-meta">
              <span>Size: ${escapeHtml(opt.size)} (${escapeHtml(opt.unit)})</span>
              ${stockBadge}
            </div>`;
          btn.addEventListener('click', () => sendMessage(opt.reply_value));
          grid.appendChild(btn);
        });
        tray.appendChild(grid);
        choiceRegion.appendChild(tray);
      } else if (data.substitute) {
        const sub = data.substitute;
        const tray = document.createElement('div');
        tray.className = 'choice-tray sub-tray';
        tray.innerHTML = `
          <div class="choice-title">
            Past purchase unavailable: <strong>${escapeHtml(sub.requested_name)}</strong>
            <span class="badge badge-red">SOLD OUT</span>
          </div>
          <div class="option-card" style="cursor:default;">
            <div class="option-card-head">
              <span>Substitute: ${escapeHtml(sub.substitute_name)}</span>
              <span>${formatINR(sub.substitute_price)}</span>
            </div>
            <div class="option-card-meta">
              <span>Size: ${escapeHtml(sub.substitute_size)} (${escapeHtml(sub.substitute_unit)})</span>
              <span class="badge badge-green">${sub.substitute_stock} in stock</span>
            </div>
          </div>
          <div class="sub-actions">
            <button type="button" class="btn-primary" id="acceptSubBtn">Yes, add ${escapeHtml(sub.substitute_name)} (${formatINR(sub.substitute_price)})</button>
            <button type="button" class="btn-secondary" id="declineSubBtn">No, skip biscuit</button>
          </div>`;
        choiceRegion.appendChild(tray);
        document.getElementById('acceptSubBtn').addEventListener('click', () => sendMessage('Haan, Good Day de do'));
        document.getElementById('declineSubBtn').addEventListener('click', () => sendMessage('Nahi, rehne do'));
      }
    }

    function renderReceipt(data) {
      const order = data.last_order;
      const quote = data.quote;
      const cart = data.cart || [];

      if (order && order.ok) {
        const replayed = Boolean(order.already_processed);
        receiptStatusBadge.className = replayed ? 'badge badge-amber' : 'badge badge-green';
        receiptStatusBadge.textContent = replayed ? 'CONFIRMED (REPLAYED)' : 'PAID & CONFIRMED';
        receiptSub.textContent = `RECEIPT #${order.order_id} \u00b7 ATOMIC SQLITE CHECKOUT`;

        const rows = (order.items || []).map(item => `
          <tr>
            <td><strong>${escapeHtml(item.product_name)}</strong><br/><span style="font-size:0.75rem;color:var(--muted);">Remaining stock: ${item.remaining_stock ?? '-'}</span></td>
            <td class="num">${item.quantity}</td>
            <td class="num">${formatINR(item.unit_price)}</td>
            <td class="num"><strong>${formatINR(item.line_total)}</strong></td>
          </tr>`).join('');

        const replayBanner = replayed
          ? `<div class="badge badge-amber" style="margin-bottom:10px; display:inline-flex;">Idempotent guard active: stock was NOT deducted twice</div>`
          : '';

        const lowAlerts = (order.low_stock_items || []).length
          ? `<div class="badge badge-amber" style="margin-top:10px; display:inline-flex;">LOW STOCK ALERT: ${order.low_stock_items.map(x => `${escapeHtml(x.product_name)} (${x.remaining_stock} left)`).join(', ')}</div>`
          : '';

        receiptBody.innerHTML = `
          ${replayBanner}
          <table class="receipt-lines">
            <thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">Amount</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="receipt-total-row">
            <span>Final Receipt Total</span>
            <span class="receipt-total-amount">${formatINR(order.total_amount)}</span>
          </div>
          ${lowAlerts}
          <div class="receipt-actions">
            <button type="button" class="btn-secondary" onclick="sendMessage('Haan confirm kar do')">Test Repeat Confirm (Idempotent)</button>
          </div>`;
      } else if (quote && quote.ok) {
        receiptStatusBadge.className = 'badge badge-amber';
        receiptStatusBadge.textContent = 'QUOTE READY';
        receiptSub.textContent = 'STORED-PRICE QUOTE \u00b7 AWAITING CONFIRMATION';
        const rows = (quote.lines || []).map(line => `
          <tr>
            <td><strong>${escapeHtml(line.product_name)}</strong><br/><span style="font-size:0.75rem;color:var(--muted);">${line.available_stock} in stock</span></td>
            <td class="num">${line.quantity}</td>
            <td class="num">${formatINR(line.unit_price)}</td>
            <td class="num"><strong>${formatINR(line.line_total)}</strong></td>
          </tr>`).join('');
        receiptBody.innerHTML = `
          <table class="receipt-lines">
            <thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">Amount</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="receipt-total-row">
            <span>Quote Total</span>
            <span class="receipt-total-amount">${formatINR(quote.total_amount)}</span>
          </div>
          <div class="receipt-actions">
            <button type="button" class="btn-primary" onclick="sendMessage('Haan confirm kar do')">Confirm Order (${formatINR(quote.total_amount)})</button>
            <button type="button" class="btn-secondary" onclick="sendMessage('Nahi, cancel kar do')">Cancel</button>
          </div>`;
      } else if (cart.length) {
        receiptStatusBadge.className = 'badge badge-neutral';
        receiptStatusBadge.textContent = 'ITEMS IN CART';
        receiptSub.textContent = 'RESOLVING REMAINING ITEMS BEFORE QUOTE';
        const approx = cart.reduce((acc, c) => acc + Number(c.unit_price) * Number(c.quantity), 0);
        const rows = cart.map(c => `
          <tr>
            <td><strong>${escapeHtml(c.name)}</strong></td>
            <td class="num">${c.quantity}</td>
            <td class="num">${formatINR(c.unit_price)}</td>
            <td class="num">${formatINR(c.unit_price * c.quantity)}</td>
          </tr>`).join('');
        receiptBody.innerHTML = `
          <table class="receipt-lines">
            <thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">Subtotal</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div class="receipt-total-row">
            <span>Pending Subtotal</span>
            <span class="receipt-total-amount">${formatINR(approx)}</span>
          </div>`;
      } else {
        receiptStatusBadge.className = 'badge badge-neutral';
        receiptStatusBadge.textContent = 'NO QUOTE YET';
        receiptSub.textContent = 'KIRANA STORE \u00b7 STORED PRICES (INR)';
        receiptBody.innerHTML = `<p style="margin:0;color:var(--muted);font-size:0.88rem;">Counter is ready. Send a Hinglish order to generate a stored-price quote before checkout.</p>`;
      }

      // Render supplier drafts ONLY when backend returned/persisted them
      const drafts = data.drafts || [];
      if (drafts.length) {
        draftsContainer.innerHTML = drafts.map(d => `
          <div class="draft-card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong>Supplier Draft: ${escapeHtml(d.draft_id)}</strong>
              <span class="badge badge-amber">${escapeHtml(d.status || 'draft_pending_approval')}</span>
            </div>
            <div style="font-size:0.78rem;color:var(--muted);margin-top:4px;">
              SKU: ${escapeHtml(d.sku)} &middot; Restock +${d.suggested_qty} &middot; File: ${escapeHtml(d.file_path)}
            </div>
            <pre class="draft-message">${escapeHtml(d.message || '')}</pre>
          </div>`).join('');
      } else {
        draftsContainer.innerHTML = '';
      }
    }

    function renderShelfAndCustomer(data) {
      const pastList = (data.customer && data.customer.past_purchases) ? data.customer.past_purchases : [];
      const pastSkus = new Set(pastList.map(p => p.sku));
      const pastBiscuit = pastList.find(p => p.category === 'biscuits') || pastList[0];

      if (pastBiscuit) {
        const statusHtml = pastBiscuit.sold_out
          ? '<span class="badge badge-red">SOLD OUT</span>'
          : `<span class="badge badge-green">${pastBiscuit.stock_qty} in stock</span>`;
        customerPill.innerHTML = `${escapeHtml(data.customer.name)} &middot; Last biscuit: ${escapeHtml(pastBiscuit.name)} ${statusHtml}`;
        pastPurchaseBanner.innerHTML = `
          <div style="padding:8px 10px;border-radius:8px;background:#FAF5E8;border:1px solid var(--border);font-size:0.82rem;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <span><span class="badge badge-neutral">PAST PURCHASE</span> <strong>${escapeHtml(pastBiscuit.name)}</strong> (${formatINR(pastBiscuit.unit_price)})</span>
            ${statusHtml}
          </div>`;
      }

      invBody.innerHTML = (data.inventory || []).map(p => {
        const isPast = pastSkus.has(p.sku);
        let statusTag = '<span class="badge badge-green">IN STOCK</span>';
        if (p.stock_qty === 0) {
          statusTag = '<span class="badge badge-red">SOLD OUT</span>';
        } else if (p.stock_qty <= p.reorder_threshold) {
          statusTag = '<span class="badge badge-amber">LOW STOCK</span>';
        }
        const pastTag = isPast ? ' <span class="badge badge-neutral">LAST ORDER</span>' : '';
        return `
          <tr class="${isPast ? 'past-row' : ''}">
            <td><strong>${escapeHtml(p.name)}</strong>${pastTag}<br/><span style="font-size:0.74rem;color:var(--muted);">${escapeHtml(p.sku)}</span></td>
            <td class="num">${formatINR(p.unit_price)}</td>
            <td class="num"><strong>${p.stock_qty}</strong> <span style="color:var(--muted);font-size:0.74rem;">/ min ${p.reorder_threshold}</span></td>
            <td>${statusTag}</td>
          </tr>`;
      }).join('');
    }

    function renderTrace(data) {
      const trace = data.trace || [];
      toolCountBadge.textContent = `${trace.length} MCP ${trace.length === 1 ? 'call' : 'calls'}`;
      const servers = Object.entries(data.discovered_tools || {}).map(([srv, tools]) => `${srv} (${tools.length})`).join(' \u00b7 ');
      discoveredSummary.textContent = servers ? `Discovered servers: ${servers}` : '';
      traceList.innerHTML = trace.length
        ? trace.slice().reverse().map(t => `
            <div class="trace-item">
              <div style="display:flex;justify-content:space-between;gap:8px;align-items:center;">
                <span class="badge ${t.ok ? 'badge-green' : 'badge-red'}">${escapeHtml(t.server)}.${escapeHtml(t.tool)}</span>
                <span style="color:var(--muted);">${t.duration_ms} ms</span>
              </div>
              <div style="margin-top:4px;">args=${escapeHtml(JSON.stringify(t.arguments))}</div>
              <div style="color:var(--muted);">outcome=${escapeHtml(JSON.stringify(t.outcome).slice(0, 180))}</div>
            </div>`).join('')
        : '<div style="color:var(--muted);">No MCP calls yet. Submit an order to trace live tool calls.</div>';
    }

    function renderMobileSticky(data) {
      if (data.last_order && data.last_order.ok) {
        mobileStateLabel.textContent = data.last_order.already_processed ? 'Already confirmed' : `Receipt #${data.last_order.order_id}`;
        mobileTotalLabel.textContent = formatINR(data.last_order.total_amount);
        mobileNextBtn.textContent = 'Confirm Again';
      } else if (data.quote && data.quote.ok) {
        mobileStateLabel.textContent = 'Quote ready';
        mobileTotalLabel.textContent = formatINR(data.quote.total_amount);
        mobileNextBtn.textContent = `Confirm (${formatINR(data.quote.total_amount)})`;
      } else if (data.substitute) {
        mobileStateLabel.textContent = 'Substitute offered';
        mobileTotalLabel.textContent = formatINR((data.cart || []).reduce((a, c) => a + c.unit_price * c.quantity, 0));
        mobileNextBtn.textContent = 'Choose Biscuit';
      } else if (data.clarification) {
        mobileStateLabel.textContent = 'Clarification needed';
        mobileTotalLabel.textContent = formatINR((data.cart || []).reduce((a, c) => a + c.unit_price * c.quantity, 0));
        mobileNextBtn.textContent = 'Pick Option';
      } else {
        mobileStateLabel.textContent = 'Counter ready';
        mobileTotalLabel.textContent = formatINR(0);
        mobileNextBtn.textContent = 'Fill Sample';
      }
    }

    function applyState(data) {
      latestState = data;
      stateBadge.textContent = data.state || 'COLLECTING';
      renderChoiceRegion(data);
      renderReceipt(data);
      renderShelfAndCustomer(data);
      renderTrace(data);
      renderMobileSticky(data);
    }

    async function refreshState() {
      const res = await fetch('/api/state');
      if (!res.ok) throw new Error(`State check failed (${res.status})`);
      const data = await res.json();
      applyState(data);
    }

    async function sendMessage(text) {
      const trimmed = String(text || '').trim();
      if (!trimmed || isBusy) return;
      clearError();
      addMsg(trimmed, 'user', 'Customer');
      setBusy(true, 'Waiting for local Ollama (qwen2.5:7b) & MCP tools...');
      const pendingBubble = addMsg('Checking inventory, history, and pricing via MCP...', 'pending', 'Kirana Agent');

      try {
        const res = await fetch('/api/chat', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({message: trimmed})
        });
        let data = {};
        try { data = await res.json(); } catch (_) {}
        pendingBubble.remove();
        if (!res.ok) {
          throw new Error(data.error || `Server error (${res.status})`);
        }
        const meta = `Kirana Agent \u00b7 ${data.state} \u00b7 ${data.nlu_source}`;
        addMsg(data.reply, 'bot', meta);
        await refreshState();
      } catch (err) {
        pendingBubble.remove();
        showError(`Could not process message (${err.message}). Make sure Ollama is running and retry.`, trimmed);
      } finally {
        setBusy(false);
        msgInput.focus();
      }
    }

    function retryLastMessage() {
      if (lastFailedMessage) {
        const msg = lastFailedMessage;
        clearError();
        sendMessage(msg);
      }
    }

    function handleSubmit(e) {
      e.preventDefault();
      const val = msgInput.value;
      if (!val.trim() || isBusy) return;
      msgInput.value = '';
      sendMessage(val);
    }

    function handleMobileNext() {
      if (!latestState) return;
      if (latestState.quote && latestState.quote.ok) {
        sendMessage('Haan confirm kar do');
      } else if (latestState.last_order && latestState.last_order.ok) {
        sendMessage('Haan confirm kar do');
      } else if (latestState.clarification || latestState.substitute) {
        choiceRegion.scrollIntoView({behavior: 'smooth', block: 'center'});
        const firstOpt = choiceRegion.querySelector('button');
        if (firstOpt) firstOpt.focus();
      } else {
        fillSampleOrder();
        msgInput.scrollIntoView({behavior: 'smooth', block: 'center'});
      }
    }

    async function resetDemo() {
      if (isBusy) return;
      clearError();
      setBusy(true, 'Resetting seed database...');
      try {
        const res = await fetch('/api/reset', {method: 'POST'});
        if (!res.ok) throw new Error(`Reset failed (${res.status})`);
        chatLog.innerHTML = '';
        addMsg('Counter reset. Sample Hinglish order ready when you are.', 'bot', 'Kirana Agent');
        await refreshState();
      } catch (err) {
        showError(`Reset failed: ${err.message}`);
      } finally {
        setBusy(false);
      }
    }

    refreshState().catch(err => showError(`Failed to load counter state: ${err.message}`));
  </script>
</body>
</html>
"""


def create_app(
    db_path: Path | str | None = None,
    drafts_dir: Path | str | None = None,
) -> Starlette:
    """Create the Starlette web application wrapping KiranaMCPHub and KiranaAgent."""
    resolved_db = Path(db_path or os.environ.get("KIRANA_DB_PATH") or "data/kirana.db")
    resolved_drafts = Path(drafts_dir or os.environ.get("KIRANA_DRAFTS_DIR") or "data/supplier_drafts")

    @asynccontextmanager
    async def lifespan(app: Starlette):
        seed_database(resolved_db, reset=not resolved_db.exists())
        async with KiranaMCPHub(db_path=resolved_db, drafts_dir=resolved_drafts) as hub:
            app.state.hub = hub
            app.state.agent = KiranaAgent(hub=hub)
            app.state.db_path = resolved_db
            app.state.latest_order = None
            yield

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(_HTML_PAGE)

    def _build_state_payload(app_state: Any) -> dict[str, Any]:
        hub: KiranaMCPHub = app_state.hub
        agent: KiranaAgent = app_state.agent
        with get_connection(app_state.db_path) as conn:
            inv = [
                dict(r)
                for r in conn.execute(
                    "SELECT sku, name, unit, unit_price, stock_qty, reorder_threshold FROM products ORDER BY sku;"
                ).fetchall()
            ]
            drafts = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT draft_id, sku, product_name, current_stock, suggested_qty,
                           message, status, file_path
                    FROM supplier_drafts
                    ORDER BY created_at DESC;
                    """
                ).fetchall()
            ]
        return {
            "state": agent.state,
            "discovered_tools": hub.discovered_tools,
            "customer": _load_customer_context(app_state.db_path, agent.customer_id),
            "inventory": inv,
            "cart": list(agent.cart.values()),
            "clarification": _serialize_clarification(agent),
            "substitute": _serialize_substitute(agent),
            "quote": agent.pending_quote,
            "last_order": app_state.latest_order if agent.last_order is not None else None,
            "drafts": drafts,
            "trace": [t.to_dict() for t in hub.trace],
        }

    async def get_state(request: Request) -> JSONResponse:
        return JSONResponse(_build_state_payload(request.app.state))

    async def chat(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        message = str(body.get("message", "")).strip()
        if not message:
            return JSONResponse({"error": "message is required"}, status_code=400)
        agent: KiranaAgent = request.app.state.agent
        result = await agent.handle_message(message)
        if agent.last_order is None:
            request.app.state.latest_order = None
        elif result.order and result.order.get("ok"):
            order_view = dict(result.order)
            if order_view.get("already_processed") and agent.last_order:
                stock_map = {
                    i["sku"]: i.get("remaining_stock")
                    for i in agent.last_order.get("items", [])
                }
                order_view["items"] = [
                    {**item, "remaining_stock": item.get("remaining_stock", stock_map.get(item["sku"]))}
                    for item in order_view.get("items", [])
                ]
                order_view["low_stock_items"] = agent.last_order.get("low_stock_items", [])
            request.app.state.latest_order = order_view
        return JSONResponse(
            {
                "reply": result.reply,
                "state": result.state,
                "nlu_source": result.nlu_source,
                "blocked_injection": result.blocked_injection,
                "quote": result.quote,
                "order": result.order,
                "low_stock_alerts": result.low_stock_alerts,
                "supplier_drafts": result.supplier_drafts,
                "mcp_calls": [t.to_dict() for t in result.mcp_calls_this_turn],
                "clarification": _serialize_clarification(agent),
                "substitute": _serialize_substitute(agent),
                "cart": list(agent.cart.values()),
                "last_order": request.app.state.latest_order if agent.last_order is not None else None,
            }
        )

    async def reset_endpoint(request: Request) -> JSONResponse:
        seed_database(request.app.state.db_path, reset=True)
        hub: KiranaMCPHub = request.app.state.hub
        hub.trace.clear()
        request.app.state.agent = KiranaAgent(hub=hub)
        request.app.state.latest_order = None
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/state", get_state, methods=["GET"]),
            Route("/api/chat", chat, methods=["POST"]),
            Route("/api/reset", reset_endpoint, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    app = create_app()
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
