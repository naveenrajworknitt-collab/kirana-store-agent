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
| `supplier_comms` (`supplier_server.py`) | `supplier:read`, `supplier:draft`, `supplier:export` | `generate_restock_draft`, `list_restock_drafts`, `export_draft_to_inventree` | `kirana://supplier/drafts` |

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
uv pip install --python .venv/bin/python --link-mode=copy -e ".[dev,ui]"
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

### Customer and owner web portals

```bash
.venv/bin/python -m kirana.accounts create-owner owner@example.com
.venv/bin/kirana-web
```

The owner setup command asks for a password at the terminal. There is no default owner account. Use `KIRANA_DB_PATH` to select another SQLite file. Open the [customer shop](http://127.0.0.1:8000/) to browse the catalog, create an account, and sign in to use the bag, Hinglish assistant, and order history. **My orders** opens itemized invoices at the prices recorded when each order was placed. The same account shares its bag and recent assistant history across browsers. The server keeps the most recent 32 conversation messages.

Sign in at the [owner dashboard](http://127.0.0.1:8000/owner) using the provisioned owner email and password. The dashboard manages products, photos, prices, inventory, supplier drafts, and store sales. JPEG, PNG, and WebP photos up to 5 MB are optional. Opening stock is recorded in the ledger in the same transaction as product creation. Back up `data/kirana.db` and its `data/kirana.photos/` directory together. If the owner's password needs replacing, run `python -m kirana.accounts reset-owner-password owner@example.com` from a trusted operator shell to rotate it and revoke its sessions.

The server enforces role and order ownership checks. Sessions use expiring, revocable HTTP-only cookies, with Secure cookies and HTTPS on Cloud Run. Passwords are salted and hashed with scrypt. Auth and assistant rate limits are durable. Customer agents can read only their permitted catalog and history tools, and only a trusted checkout path can authorize a purchase. Legacy guest orders stay visible to the owner. They are never assigned to a new customer account by email or display name.

For the old guest demo and synthetic history, use a separate local database. Demo mode accepts the local owner token and should only be run on loopback. The CLI demo and reset commands refuse to reset a database with registered accounts.

```bash
read -rsp 'Local demo owner token: ' KIRANA_OWNER_TOKEN; printf '\n'
export KIRANA_OWNER_TOKEN
KIRANA_LEGACY_DEMO=1 KIRANA_DB_PATH=data/demo.db .venv/bin/kirana-web
```

### Google Cloud Run

See the [Cloud Run deployment guide](docs/cloud-run.md) for the cost estimate, approval checkpoint, Firestore and Storage setup, Secret Manager, and emulator tests.

### Automated Test & Security Suite
```bash
.venv/bin/pytest -v
bandit -r src -q
gitleaks git --no-banner -v
```

---

## 5. Optional InvenTree purchase-order export

In **/owner**, use **Export to InvenTree** on a pending supplier draft. The export creates a pending purchase order and a line for the saved draft quantity. The draft row shows the InvenTree reference, order ID, and exported quantity. Use **Mark Ordered** separately when you confirm the order locally. Shop stock, checkout, the inventory ledger, and recommendations remain in the store database. Export calls only the InvenTree purchase-order API and does not send supplier messages.

### Run InvenTree locally with Docker

1. In a directory outside Kirana, download the `docker-compose.yml`, `.env`, and `Caddyfile` for your chosen InvenTree release. In InvenTree's `.env`, set `INVENTREE_SITE_URL` to your local URL, set `INVENTREE_HTTP_PORT` if needed, and choose a disposable data directory via `INVENTREE_EXT_VOLUME`. For a local-only demo, bind the proxy's published port to loopback. [InvenTree Docker installation](https://docs.inventree.org/en/stable/start/docker_install/)
2. From that directory, run the official initialization and start commands:

   ```bash
   docker compose run --rm inventree-server invoke update
   docker compose run --rm inventree-server invoke superuser
   docker compose up -d
   ```

3. Sign into InvenTree. Create one test company marked as a supplier, one active purchasable Maggi 70g part representing a single packet, and a **supplier part** linking that part to the test supplier. Record the company ID and the supplier-part ID. The supplier-part ID is the record at `/api/company/part/{id}/`.
4. Create an API token for an account with permission to view the supplier part and list and add purchase orders and their line items. Open the installed instance's `/api-doc/` and check `GET /api/company/part/{id}/`, `GET/POST /api/order/po/`, and `GET/POST /api/order/po-line/`. Confirm the order accepts a custom `reference` and starts Pending, and the line takes `order`, supplier `part`, `quantity`, `reference`, and `merge_items`. [InvenTree REST API and authentication](https://docs.inventree.org/en/stable/api/)
5. In the test instance's purchasing settings, set **Purchase Order Reference Pattern** to `KIRANA-DRAFT-{ref}`. Kirana writes `KIRANA-<draft_id>` into the purchase order's Reference field, so a restrictive pattern such as the default `PO-{ref:04d}` rejects the export. This setting also controls how InvenTree generates references for other new purchase orders on that instance.

### Configure and use Kirana

Set these variables in the backend process environment before starting `kirana-web`. Replace the example IDs with your own. Enter secrets interactively or inject them from your environment manager.

```bash
export KIRANA_INVENTREE_URL=http://127.0.0.1:1337
read -rsp 'InvenTree API token: ' KIRANA_INVENTREE_TOKEN; printf '\n'
export KIRANA_INVENTREE_TOKEN
export KIRANA_INVENTREE_SKU_MAP='{"maggi_70g":{"supplier_id":"sup_nestle","company_id":7,"supplier_part_id":12}}'
# Use the password-protected owner portal, or choose the separate legacy demo above.
.venv/bin/kirana-web
```

Each SKU entry binds the saved Kirana supplier ID to a specific InvenTree supplier company and supplier part. Keep credentials out of Git. The local demo runs with the InvenTree variables unset. For a synthetic 24-packet check, use **Load Synthetic Demo History (28d)** in the disposable legacy demo, create the Maggi draft, and export it from **/owner**.

An incomplete export can be retried from the same draft. Kirana reconciles the exact `KIRANA-<draft_id>` order reference and its `-LINE` item reference, using the quantity recorded when export started. If a write times out and its record stays absent, verify the request has finished on the InvenTree server before manually creating the missing pending order or line with the same reference, supplier part, and quantity. Then retry in Kirana to link it. Keep the original server and mapping in place while completing the export.

Mocked API tests are in `tests/test_inventree.py`. The owner-route authentication check runs in `tests/test_web.py`. A separate live check used InvenTree 1.7.5 (API 570) and its installed `/api-doc/` schema. The 24-packet synthetic draft produced one pending purchase order and one line across concurrent requests and a repeat export.

---

## 6. Original hackathon demo results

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
