"""Customer Kirana Storefront Starlette application."""

from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from kirana.agent import KiranaAgent
from kirana.db import get_connection, seed_database
from kirana.mcp_hub import KiranaMCPHub
from kirana.storefront import (
    ShopperSession,
    assistant_status_label,
    execute_bag_checkout,
    format_customer_reply,
    load_customer_catalog,
    refresh_bag_quote,
    serialize_bag,
    serialize_clarification_cards,
    serialize_substitute_card,
    update_bag_item,
    verify_owner_auth,
)

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SESSION_COOKIE = "kirana_session"


def _load_storefront_html() -> str:
    return (_TEMPLATES_DIR / "storefront.html").read_text(encoding="utf-8")


def create_app(
    db_path: Path | str | None = None,
    drafts_dir: Path | str | None = None,
) -> Starlette:
    """Create the customer-facing Kirana storefront Starlette app with 4 MCP servers."""
    resolved_db = Path(db_path or os.environ.get("KIRANA_DB_PATH") or "data/kirana.db")
    resolved_drafts = Path(drafts_dir or os.environ.get("KIRANA_DRAFTS_DIR") or "data/supplier_drafts")
    storefront_html = _load_storefront_html()

    @asynccontextmanager
    async def lifespan(app: Starlette):
        seed_database(resolved_db, reset=not resolved_db.exists())
        async with KiranaMCPHub(db_path=resolved_db, drafts_dir=resolved_drafts) as hub:
            app.state.hub = hub
            app.state.db_path = resolved_db
            app.state.sessions = {}
            yield

    def _get_or_create_session(request: Request) -> tuple[ShopperSession, bool]:
        sessions: dict[str, ShopperSession] = request.app.state.sessions
        sid = request.cookies.get(_SESSION_COOKIE) or request.headers.get("X-Session-Id")
        is_new = False
        if not sid or sid not in sessions:
            sid = secrets.token_urlsafe(18)
            sessions[sid] = ShopperSession(
                session_id=sid,
                agent=KiranaAgent(hub=request.app.state.hub),
            )
            is_new = True
        return sessions[sid], is_new

    def _attach_session_cookie(response: HTMLResponse | JSONResponse, session: ShopperSession, is_new: bool) -> None:
        if is_new:
            response.set_cookie(
                key=_SESSION_COOKIE,
                value=session.session_id,
                httponly=True,
                samesite="lax",
                path="/",
            )

    def _build_customer_state(app_state: Any, session: ShopperSession) -> dict[str, Any]:
        catalog = load_customer_catalog(app_state.db_path)
        bag = serialize_bag(session.agent, session.bag_quote or session.agent.pending_quote)
        return {
            "catalog": catalog["items"],
            "categories": catalog["categories"],
            "bag": bag,
            "assistant": {
                "messages": list(session.messages),
                "status": assistant_status_label(session.agent),
                "clarification": serialize_clarification_cards(session.agent),
                "substitute": serialize_substitute_card(session.agent),
            },
            "order_confirmation": session.last_order,
        }

    async def index(request: Request) -> HTMLResponse:
        session, is_new = _get_or_create_session(request)
        resp = HTMLResponse(storefront_html)
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def get_catalog(request: Request) -> JSONResponse:
        q = request.query_params.get("q", "")
        category = request.query_params.get("category", "")
        return JSONResponse(load_customer_catalog(request.app.state.db_path, query=q, category=category))

    async def get_state(request: Request) -> JSONResponse:
        session, is_new = _get_or_create_session(request)
        async with session.lock:
            payload = _build_customer_state(request.app.state, session)
        resp = JSONResponse(payload)
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def bag_item(request: Request) -> JSONResponse:
        session, is_new = _get_or_create_session(request)
        body: dict[str, Any] = await request.json()
        sku = str(body.get("sku", "")).strip()
        if not sku:
            return JSONResponse({"error": "Product identifier is required."}, status_code=400)
        quantity = body.get("quantity")
        delta = body.get("delta")
        async with session.lock:
            ok, status_code, err_msg = await update_bag_item(
                request.app.state.hub,
                session,
                sku=sku,
                quantity=int(quantity) if quantity is not None else None,
                delta=int(delta) if delta is not None else None,
            )
            if not ok:
                resp = JSONResponse({"error": err_msg}, status_code=status_code)
                _attach_session_cookie(resp, session, is_new)
                return resp
            payload = _build_customer_state(request.app.state, session)
        resp = JSONResponse(payload)
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def bag_checkout(request: Request) -> JSONResponse:
        session, is_new = _get_or_create_session(request)
        requested_key: str | None = None
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("idempotency_key"):
                requested_key = str(body["idempotency_key"])
        except Exception:
            requested_key = None

        async with session.lock:
            ok, status_code, err_msg, order = await execute_bag_checkout(
                request.app.state.hub,
                session,
                requested_key=requested_key,
            )
            state_payload = _build_customer_state(request.app.state, session)
        if not ok:
            resp = JSONResponse({"error": err_msg, "state": state_payload}, status_code=status_code)
            _attach_session_cookie(resp, session, is_new)
            return resp
        resp = JSONResponse({"ok": True, "order": order, "state": state_payload})
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def chat(request: Request) -> JSONResponse:
        session, is_new = _get_or_create_session(request)
        body: dict[str, Any] = await request.json()
        message = str(body.get("message", "")).strip()
        if not message:
            return JSONResponse({"error": "Please enter a message."}, status_code=400)

        async with session.lock:
            agent = session.agent
            # Allow adding more groceries seamlessly even if bag was previously quoted
            if agent.state == "AWAITING_CONFIRMATION":
                preview = await agent.nlu.parse(message, state=agent.state)
                if preview.intent not in ("confirm_order", "cancel_order"):
                    agent.state = "COLLECTING"
                    agent.pending_quote = None
                    agent.pending_idempotency_key = None

            session.messages.append({"role": "user", "text": message})
            result = await agent.handle_message(message)
            reply_text = format_customer_reply(agent, result)
            session.messages.append({"role": "assistant", "text": reply_text})

            if result.order and result.order.get("ok"):
                from kirana.storefront import sanitize_order_confirmation

                session.last_order = sanitize_order_confirmation(result.order)
                session.last_checkout_key = agent.last_idempotency_key
                session.pending_checkout_key = None
                session.bag_quote = None
            else:
                if agent.cart and session.last_order is not None:
                    session.last_order = None
                    session.last_checkout_key = None
                await refresh_bag_quote(request.app.state.hub, session)

            state_payload = _build_customer_state(request.app.state, session)

        resp = JSONResponse({"reply": reply_text, "state": state_payload})
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def reset_session(request: Request) -> JSONResponse:
        session, is_new = _get_or_create_session(request)
        async with session.lock:
            session.agent = KiranaAgent(hub=request.app.state.hub)
            session.messages.clear()
            session.bag_quote = None
            session.pending_checkout_key = None
            session.last_checkout_key = None
            session.last_order = None
            state_payload = _build_customer_state(request.app.state, session)
        resp = JSONResponse({"ok": True, "state": state_payload})
        _attach_session_cookie(resp, session, is_new)
        return resp

    async def owner_diagnostics(request: Request) -> JSONResponse:
        if not verify_owner_auth(request.headers.get("Authorization")):
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        hub: KiranaMCPHub = request.app.state.hub
        with get_connection(request.app.state.db_path) as conn:
            inventory = [
                dict(r)
                for r in conn.execute(
                    "SELECT sku, name, stock_qty, reorder_threshold, unit_price FROM products ORDER BY sku;"
                ).fetchall()
            ]
            drafts = [
                dict(r)
                for r in conn.execute(
                    "SELECT draft_id, sku, suggested_qty, status, file_path, message FROM supplier_drafts ORDER BY created_at DESC;"
                ).fetchall()
            ]
        return JSONResponse(
            {
                "discovered_tools": hub.discovered_tools,
                "inventory": inventory,
                "supplier_drafts": drafts,
                "mcp_trace": [t.to_dict() for t in hub.trace],
            }
        )

    return Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/catalog", get_catalog, methods=["GET"]),
            Route("/api/state", get_state, methods=["GET"]),
            Route("/api/bag/item", bag_item, methods=["POST"]),
            Route("/api/bag/checkout", bag_checkout, methods=["POST"]),
            Route("/api/chat", chat, methods=["POST"]),
            Route("/api/reset", reset_session, methods=["POST"]),
            Route("/api/owner/diagnostics", owner_diagnostics, methods=["GET"]),
            Mount("/static", app=StaticFiles(directory=str(_STATIC_DIR)), name="static"),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    app = create_app()
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
