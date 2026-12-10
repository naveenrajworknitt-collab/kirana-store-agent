# Kirana Store Agent — Design Spec

**Date:** 2026-12-10  
**Event:** Bangalore Hackathon: Beyond Tool Calling with MCP (Problem 3: Kirana Store Agent)  
**Tracks:** Agentic workflows, Tool integrations, Security, Automation

## 1. Goal & Scope
Build a production-style **Kirana Store Agent** MVP in Python using **SQLite**, the official **MCP Python SDK (`mcp`)**, and **local Ollama `qwen2.5:7b`**, running in **WSL Ubuntu** with an isolated `.venv`. Deliver a verified CLI demo first (with live MCP tool-call tracing and a resettable seed dataset), followed by automated tests, security checks, `README.md`, a Commudle submission summary, and an optional lightweight web UI after the CLI demo passes.

## 2. Architecture
- **4 Independent `FastMCP` (`stdio`) Servers** connected via real `mcp.ClientSession` sessions (`mcp_hub.py`):
  1. `inventory_server`: `search_products`, `get_product`, `suggest_substitutes`, `check_low_stock`, resource `kirana://inventory/catalog`.
  2. `customer_server` (read-only least privilege): `get_customer_profile`, `get_last_ordered_by_category`, resource `kirana://customers/{customer_id}/history`.
  3. `billing_server`: `create_quote` (stored prices only), `checkout_order` (requires `confirmed=True`, HMAC-scoped capability token, idempotency key, and `BEGIN IMMEDIATE` atomic stock recheck + deduction), resource `kirana://billing/orders/{order_id}`.
  4. `supplier_server`: `generate_restock_draft` (persists DB draft + writes draft file), `list_restock_drafts`, resource `kirana://supplier/drafts`.
- **Hybrid Agent Orchestrator (`agent.py` + `llm.py`)**:
  - `qwen2.5:7b` (via `http://127.0.0.1:11434/api/chat`) extracts structured Hinglish intents, items, quantities, and history references into a Pydantic schema (`ParsedTurn`) and formats natural Hinglish responses.
  - A deterministic multi-turn state machine (`COLLECTING` -> `AWAITING_CLARIFICATION` -> `AWAITING_SUBSTITUTE` -> `AWAITING_CONFIRMATION` -> `COMPLETED`) enforces clarification on ambiguity, waiting on substitute acceptance/decline, explicit quote confirmation, atomic checkout, and post-checkout supplier draft generation.
- **Security Controls (`security.py`)**:
  - Prompt-injection detector rejecting attempts to override prices, bypass confirmation, or inject tool commands.
  - Stored-price authority in `billing_server` (client cannot pass prices).
  - Session-scoped HMAC capability tokens (`billing:checkout`, `supplier:draft`) verified server-side.
  - Secrets/env hygiene: `.env` values are never logged or committed.

## 3. Seed & Verification Scenarios
- **Seed Data (`seed_database`)**:
  - Customer `cust_ravi` with prior order of `parle_g_100g` (Parle-G Gold Biscuit 100g).
  - `maggi_70g` (₹14, stock `6`, reorder threshold `5`) — selling 2 drops stock to `4`, triggering low-stock alert + supplier draft.
  - `amul_milk_500ml` (₹28, stock `12`) and `amul_milk_1l` (₹54, stock `8`) — allows testing milk clarification (`"500ml"` vs `"1L"`).
  - `parle_g_100g` (₹10, stock `0`, sold out) and `good_day_100g` (₹20, stock `10`, substitute in `biscuits` category).
- **Mandatory Verified Flows**:
  1. End-to-end demo: *"Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha."* -> milk clarification -> Parle-G sold out -> Good Day substitute offered & accepted -> quote -> confirmation -> atomic checkout -> Maggi low-stock alert -> supplier draft -> full MCP call trace.
  2. Repeated confirmation idempotency: confirming the same order twice does not deduct stock twice.
  3. Substitute decline: declining the substitute leaves substitute and sold-out stock untouched.
  4. Prompt-injection & stale-stock recheck tests.
