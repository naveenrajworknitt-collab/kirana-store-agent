# Kirana Store Agent — MCP Hackathon MVP (Problem 3)

A working Hinglish neighborhood store (**Kirana Store**) agent built for **Bangalore Hackathon: Beyond Tool Calling with MCP** (Hackmamba & KNOTiC, with support from Google for Developers).

The agent connects over **real Model Context Protocol (`mcp` Python SDK v2.3.0) `stdio` client sessions** to **four independent local MCP servers** backed by **SQLite (WAL mode)** and **local Ollama `qwen2.5:7b`**, with live MCP tool-call tracing, prompt-injection defense, HMAC capability scoping, atomic idempotent checkout, and automatic supplier restock drafting.

---

## 1. Architecture

```text
Customer (Hinglish CLI / Starlette Web UI)
   │
   ▼
KiranaAgent (src/kirana/agent.py)
   ├── Security Guard (src/kirana/security.py): prompt-injection filter + HMAC scope tokens
   ├── HinglishNLU (src/kirana/llm.py): local Ollama qwen2.5:7b JSON parser
   └── KiranaMCPHub (src/kirana/mcp_hub.py): 4 real mcp.ClientSession (stdio_client) connections
          │
          ├──► inventory_server       (search_products, get_product, suggest_substitutes, check_low_stock)
          ├──► customer_server        (get_customer_profile, get_last_ordered_by_category) [read-only]
          ├──► billing_server         (create_quote, checkout_order) [stored prices + BEGIN IMMEDIATE]
          └──► supplier_server        (generate_restock_draft, list_restock_drafts) [DB + .md drafts]
                 │
                 ▼
          SQLite (data/kirana.db, WAL mode) + data/supplier_drafts/*.md
```

### Hackathon Track Alignment
- **Agentic Workflows:** Multi-turn state machine (`COLLECTING` -> `AWAITING_CLARIFICATION` -> `AWAITING_SUBSTITUTE` -> `AWAITING_CONFIRMATION` -> `COMPLETED`) that chains MCP `list_tools()`, history resolution, substitute negotiation, stored-price quoting, and restock workflows.
- **Tool Integrations:** Four separate `MCPServer` processes exposing both **Tools** and **Resources** backed by SQLite and filesystem restock draft files.
- **Security:** Prompt-injection detection (`detect_prompt_injection`), read-only least-privilege separation on `customer_history`, stored-price authority in `billing` (client prices ignored), explicit confirmation gate before checkout, session-scoped HMAC capability tokens (`billing:checkout`, `supplier:draft`), redacted `audit_log`, and `idempotency_key` replay protection.
- **Automation:** Executes real atomic `BEGIN IMMEDIATE` stock deductions, order persistence, low-stock alerting, and supplier draft generation.

---

## 2. Declared MCP Tools, Resources & Project Stack

### Four Local MCP Servers (`src/kirana/servers/`)
| Server (`stdio`) | Scope | Declared Tools | Declared Resources |
| --- | --- | --- | --- |
| `inventory` (`inventory_server.py`) | `inventory:read` | `search_products`, `get_product`, `suggest_substitutes`, `check_low_stock` | `kirana://inventory/catalog` |
| `customer_history` (`customer_server.py`) | `customer:read` (read-only) | `get_customer_profile`, `get_last_ordered_by_category` | `kirana://customers/{customer_id}/history` |
| `billing` (`billing_server.py`) | `billing:quote`, `billing:checkout` | `create_quote`, `checkout_order` | `kirana://billing/orders/{order_id}` |
| `supplier_comms` (`supplier_server.py`) | `supplier:read`, `supplier:draft` | `generate_restock_draft`, `list_restock_drafts` | `kirana://supplier/drafts` |

### External Tools & Libraries Used
- **Runtime & SDKs:** Python 3.12 (`.venv` via `uv`), `mcp` (`2.3.0`), `httpx`, `pydantic`, `rich`, `starlette`, `uvicorn`, `sqlite3`
- **Local LLM:** Ollama `qwen2.5:7b` at `http://127.0.0.1:11434`
- **Testing & Security:** `pytest`, `pytest-asyncio`, `bandit`, `semgrep`, `gitleaks`

---

## 3. Setup (WSL Ubuntu Single Environment)

Prerequisites: WSL Ubuntu with `uv`, `git`, and local Ollama serving `qwen2.5:7b` on `127.0.0.1:11434`.

```bash
cd /mnt/c/Users/Naveenrajpalani/ai-dev-tools/new-agent
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --link-mode=copy -e ".[dev]"
```

Reset and seed the SQLite dataset (`data/kirana.db`):

```bash
.venv/bin/kirana-agent --reset
```

---

## 4. Demo & Test Commands

### End-to-End CLI Demo (Substitute + Low-Stock Supplier Draft + Idempotent Repeat Confirm)
```bash
.venv/bin/kirana-agent --demo
```
Runs:
1. `"Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha."`
2. `"500ml"` (resolves milk ambiguity between `Amul Taaza Milk 500ml` and `1L`)
3. `"Haan, Good Day de do"` (accepts `Britannia Good Day Butter 100g` substitute for sold-out `Parle-G Gold Biscuit 100g`)
4. `"Haan confirm kar do"` (atomic checkout + Maggi low-stock alert + supplier draft)
5. `"Haan confirm kar do"` (verifies repeated confirmation does not deduct stock twice)

### Substitute-Decline CLI Demo (Stock Unchanged)
```bash
.venv/bin/kirana-agent --decline-demo
```

### Interactive Hinglish CLI
```bash
.venv/bin/kirana-agent
# Commands inside REPL: /stock, /drafts, /trace, /reset, /quit
```

### Lightweight Web UI (Post-CLI)
```bash
.venv/bin/kirana-web
# Open http://127.0.0.1:8000
```

### Automated Test & Security Suite
```bash
.venv/bin/pytest -v
bandit -r src -q
gitleaks git --no-banner -v
```

---

## 5. Verified Results

- **Automated Test Suite (`.venv/bin/pytest -v`):** **11 passed** across:
  - `tests/test_db_and_security.py` (3 tests: seed dataset, prompt-injection detection, HMAC scope tokens)
  - `tests/test_mcp_servers.py` (2 tests: real `stdio_client` discovery + 4-server flow + scope/confirm guards + idempotency + atomic stale-stock rollback)
  - `tests/test_llm_and_hub.py` (2 tests: `KiranaMCPHub` discovery/resources/trace + live Ollama `qwen2.5:7b` Hinglish parsing & missing-quantity detection)
  - `tests/test_e2e_agent.py` (3 tests: full Hinglish demo + repeat-confirm idempotency, substitute decline leaving stock unchanged, prompt-injection & ambiguous quantity)
  - `tests/test_web.py` (1 test: Starlette Web UI `/`, `/api/state`, `/api/chat`, `/api/reset`)
- **Live CLI `--demo` Run:**
  - **12 real MCP tool calls** traced across all 4 servers (`ollama:qwen2.5:7b` + deterministic guards).
  - **Order Quote & Receipt (`ORD-D21DCAE7`):** Total `Rs 76.00` (`2 x Maggi @ Rs 14` + `1 x Amul Taaza Milk 500ml @ Rs 28` + `1 x Britannia Good Day Butter 100g @ Rs 20`).
  - **Stock Changes:** `maggi_70g: 6 -> 4`, `amul_milk_500ml: 12 -> 11`, `good_day_100g: 10 -> 9`, `parle_g_100g: 0 -> 0`.
  - **Low-Stock Alert & Supplier Draft:** `maggi_70g` flagged (`4 <= 5`) and `DRAFT-B2F38083` persisted to SQLite + `data/supplier_drafts/DRAFT-B2F38083_maggi_70g.md` (`+16` packets to Nestle Distributor Bengaluru).
  - **Idempotent Repeat Confirm:** Turn 5 returned `replayed=True` with stock unchanged.
- **Live CLI `--decline-demo` Run:**
  - **4 MCP tool calls** traced; declining `Good Day` left all stock counts untouched (`maggi_70g=6`, `amul_milk_500ml=12`, `good_day_100g=10`, `parle_g_100g=0`, `drafts=[]`).
- **Security Checks:** `bandit -r src -q` reported **0 issues**; `gitleaks git` reported **no leaks found** (`.env` remains gitignored and untracked).
