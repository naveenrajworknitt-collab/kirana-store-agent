"""Lightweight Starlette + Uvicorn Web UI for the Kirana Store Agent."""

from __future__ import annotations

import os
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

_HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Kirana Store Agent — MCP Live Demo</title>
  <style>
    :root {
      --bg: #0f172a; --card: #1e293b; --muted: #94a3b8; --text: #f8fafc;
      --accent: #22c55e; --accent2: #38bdf8; --warn: #f59e0b; --border: #334155;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
    header { padding: 14px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
    header h1 { font-size: 1.1rem; margin: 0; }
    .grid { display: grid; grid-template-columns: 1.2fr 1fr; gap: 16px; padding: 16px; max-width: 1320px; margin: 0 auto; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; display: flex; flex-direction: column; gap: 10px; }
    .chat-log { height: 380px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; padding-right: 4px; }
    .msg { padding: 10px 12px; border-radius: 8px; white-space: pre-wrap; font-size: 0.92rem; line-height: 1.4; }
    .msg.user { background: #1d4ed8; align-self: flex-end; max-width: 85%; }
    .msg.bot { background: #0f172a; border: 1px solid var(--border); align-self: flex-start; max-width: 92%; }
    .chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .chip { background: #334155; color: var(--text); border: none; border-radius: 999px; padding: 6px 10px; font-size: 0.78rem; cursor: pointer; }
    .chip:hover { background: #475569; }
    form { display: flex; gap: 8px; }
    input[type=text] { flex: 1; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: #0f172a; color: var(--text); }
    button.primary { background: var(--accent); color: #052e16; font-weight: 600; border: none; border-radius: 8px; padding: 10px 14px; cursor: pointer; }
    button.secondary { background: #334155; color: var(--text); border: none; border-radius: 8px; padding: 8px 12px; cursor: pointer; }
    table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
    th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
    .low { color: var(--warn); font-weight: 700; }
    .trace-list { max-height: 220px; overflow-y: auto; font-family: ui-monospace, monospace; font-size: 0.78rem; display: flex; flex-direction: column; gap: 6px; }
    .trace-item { background: #0f172a; border: 1px solid var(--border); border-radius: 6px; padding: 8px; }
    .badge { display: inline-block; font-size: 0.72rem; padding: 2px 6px; border-radius: 4px; background: #0369a1; color: #e0f2fe; margin-right: 6px; }
    @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
  <header>
    <h1>Kirana Store Agent — 4 Real MCP Servers + Ollama qwen2.5:7b</h1>
    <button class="secondary" onclick="resetDemo()">Reset Seed DB</button>
  </header>
  <div class="grid">
    <section class="card">
      <strong>Customer Hinglish Chat</strong>
      <div class="chips">
        <button class="chip" onclick="sendPreset(this.textContent)">Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha.</button>
        <button class="chip" onclick="sendPreset(this.textContent)">500ml</button>
        <button class="chip" onclick="sendPreset(this.textContent)">Haan, Good Day de do</button>
        <button class="chip" onclick="sendPreset(this.textContent)">Haan confirm kar do</button>
        <button class="chip" onclick="sendPreset(this.textContent)">Nahi, rehne do</button>
      </div>
      <div id="chatLog" class="chat-log"></div>
      <form onsubmit="handleSubmit(event)">
        <input id="msgInput" type="text" placeholder="Type Hinglish order or reply..." autocomplete="off" />
        <button class="primary" type="submit">Send</button>
      </form>
    </section>

    <section style="display:flex; flex-direction:column; gap:16px;">
      <div class="card">
        <strong>Live Inventory &amp; Supplier Drafts</strong>
        <table>
          <thead><tr><th>SKU</th><th>Product</th><th>Price</th><th>Stock</th><th>Threshold</th></tr></thead>
          <tbody id="invBody"></tbody>
        </table>
        <div id="draftsBox" style="font-size:0.82rem; color: var(--muted);"></div>
      </div>

      <div class="card">
        <strong>Live MCP Tool Call Trace</strong>
        <div id="traceList" class="trace-list"></div>
      </div>
    </section>
  </div>

  <script>
    const chatLog = document.getElementById('chatLog');
    const msgInput = document.getElementById('msgInput');
    const invBody = document.getElementById('invBody');
    const traceList = document.getElementById('traceList');
    const draftsBox = document.getElementById('draftsBox');

    function addMsg(text, cls) {
      const div = document.createElement('div');
      div.className = 'msg ' + cls;
      div.textContent = text;
      chatLog.appendChild(div);
      chatLog.scrollTop = chatLog.scrollHeight;
    }

    async function refreshState() {
      const res = await fetch('/api/state');
      const data = await res.json();
      invBody.innerHTML = data.inventory.map(p => {
        const lowCls = p.stock_qty <= p.reorder_threshold ? 'low' : '';
        return `<tr><td>${p.sku}</td><td>${p.name}</td><td>Rs ${p.unit_price}</td><td class="${lowCls}">${p.stock_qty}</td><td>${p.reorder_threshold}</td></tr>`;
      }).join('');
      draftsBox.textContent = data.drafts.length
        ? 'Supplier Drafts: ' + data.drafts.map(d => `${d.draft_id} (${d.sku}: +${d.suggested_qty})`).join(', ')
        : 'Supplier Drafts: none yet';
      traceList.innerHTML = data.trace.slice().reverse().map(t =>
        `<div class="trace-item"><span class="badge">${t.server}.${t.tool}</span>${t.duration_ms}ms | ok=${t.ok}<br/>args=${JSON.stringify(t.arguments)}</div>`
      ).join('');
    }

    async function sendMessage(text) {
      if (!text.trim()) return;
      addMsg(text, 'user');
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({message: text})
      });
      const data = await res.json();
      addMsg(`[state=${data.state} | nlu=${data.nlu_source}]\n${data.reply}`, 'bot');
      await refreshState();
    }

    function sendPreset(text) { sendMessage(text); }

    function handleSubmit(e) {
      e.preventDefault();
      const val = msgInput.value;
      msgInput.value = '';
      sendMessage(val);
    }

    async function resetDemo() {
      await fetch('/api/reset', {method: 'POST'});
      chatLog.innerHTML = '';
      addMsg('Seed database & agent session reset.', 'bot');
      await refreshState();
    }

    refreshState();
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
            yield

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(_HTML_PAGE)

    async def get_state(request: Request) -> JSONResponse:
        hub: KiranaMCPHub = request.app.state.hub
        with get_connection(request.app.state.db_path) as conn:
            inv = [dict(r) for r in conn.execute("SELECT sku, name, unit_price, stock_qty, reorder_threshold FROM products ORDER BY sku;").fetchall()]
            drafts = [dict(r) for r in conn.execute("SELECT draft_id, sku, suggested_qty, status, file_path FROM supplier_drafts ORDER BY created_at DESC;").fetchall()]
        return JSONResponse(
            {
                "state": request.app.state.agent.state,
                "discovered_tools": hub.discovered_tools,
                "inventory": inv,
                "drafts": drafts,
                "trace": [t.to_dict() for t in hub.trace],
            }
        )

    async def chat(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        message = str(body.get("message", "")).strip()
        if not message:
            return JSONResponse({"error": "message is required"}, status_code=400)
        result = await request.app.state.agent.handle_message(message)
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
            }
        )

    async def reset_endpoint(request: Request) -> JSONResponse:
        seed_database(request.app.state.db_path, reset=True)
        hub: KiranaMCPHub = request.app.state.hub
        hub.trace.clear()
        request.app.state.agent = KiranaAgent(hub=hub)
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
