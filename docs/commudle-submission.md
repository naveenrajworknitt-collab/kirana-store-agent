# Kirana Store Agent — Problem 3 (Bangalore Hackathon: Beyond Tool Calling with MCP)

## Short Commudle Submission Description

**Kirana Store Agent** is a production-style Hinglish neighborhood store assistant built on **four real local MCP servers** (`inventory`, `customer_history`, `billing`, `supplier_comms`) using the official **MCP Python SDK (`mcp` v2.3.0)**, **SQLite (WAL)**, and **local Ollama `qwen2.5:7b`**.

Instead of a single monolithic script or simulated tool calls, the orchestrator spawns four independent `stdio` MCP server processes, runs live MCP tool/resource discovery (`list_tools` / `list_resources`), and chains multi-step workflows with full real-time `[MCP]` trace visibility:

- **Agentic Workflows:** `qwen2.5:7b` parses Hinglish requests (e.g., *"Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha"*) into structured items, clarifies ambiguous variants/quantities (`500ml` vs `1L`), resolves past-order references from `customer_history`, offers in-stock substitutes (`Britannia Good Day Butter 100g`) when `Parle-G` is sold out, and waits for customer consent before quoting.
- **Tool Integrations:** Connects 4 MCP servers to SQLite tables (`products`, `customers`, `customer_orders`, `supplier_drafts`, `audit_log`) and filesystem restock drafts (`data/supplier_drafts/`), exposing both MCP Tools and MCP Resources (`kirana://inventory/catalog`, `kirana://customers/{customer_id}/history`, `kirana://billing/orders/{order_id}`, `kirana://supplier/drafts`).
- **Security:** Enforces prompt-injection filtering (blocking price-tampering and confirmation-bypass attempts), stored-price-only quoting in `billing`, read-only least privilege on `customer_history`, and per-session HMAC capability tokens (`billing:checkout`, `supplier:draft`) with redacted audit logs.
- **Automation:** Executes atomic `BEGIN IMMEDIATE` SQLite checkouts with stock rechecks and `idempotency_key` replay protection (repeated confirmation never double-deducts stock), flags low stock (`Maggi 2-Minute Noodles 70g`: `6 -> 4 <= 5`), and generates supplier restock drafts automatically.
