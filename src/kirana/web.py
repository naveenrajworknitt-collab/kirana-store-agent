"""Customer Kirana Storefront Starlette application."""

from __future__ import annotations

import hmac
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
from kirana.db import get_connection, load_demo_analytics_history, seed_database
from kirana.mcp_hub import KiranaMCPHub
from kirana.storefront import (
    ShopperSession,
    assistant_status_label,
    execute_bag_checkout,
    format_customer_reply,
    get_owner_token,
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
_OWNER_COOKIE = "kirana_owner"


def _load_storefront_html() -> str:
    return (_TEMPLATES_DIR / "storefront.html").read_text(encoding="utf-8")


def _load_owner_html() -> str:
    return (_TEMPLATES_DIR / "owner.html").read_text(encoding="utf-8")


def create_app(
    db_path: Path | str | None = None,
    drafts_dir: Path | str | None = None,
) -> Starlette:
    """Create the customer-facing Kirana storefront Starlette app with 4 MCP servers."""
    resolved_db = Path(db_path or os.environ.get("KIRANA_DB_PATH") or "data/kirana.db")
    resolved_drafts = Path(drafts_dir or os.environ.get("KIRANA_DRAFTS_DIR") or "data/supplier_drafts")
    storefront_html = _load_storefront_html()
    owner_html = _load_owner_html()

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

    def _is_owner_authenticated(request: Request) -> bool:
        return verify_owner_auth(
            request.headers.get("Authorization"),
            request.cookies.get(_OWNER_COOKIE),
        )

    def _unauthorized_owner() -> JSONResponse:
        return JSONResponse(
            {"error": "Unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    async def _build_owner_dashboard_payload(request: Request, window_days: int = 28) -> dict[str, Any]:
        hub: KiranaMCPHub = request.app.state.hub
        analytics = await hub.call_tool(
            "inventory_analytics",
            "list_reorder_candidates",
            {"window_days": window_days},
        )
        with get_connection(request.app.state.db_path) as conn:
            drafts = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT d.draft_id, d.supplier_id, d.sku, d.product_name, d.current_stock,
                           d.suggested_qty, d.ordered_qty, d.received_qty, d.status, d.file_path,
                           d.message, d.created_at, d.ordered_at, d.received_at,
                           e.reference AS inventree_reference, e.order_id AS inventree_order_id,
                           e.line_id AS inventree_line_id, e.quantity AS inventree_quantity
                    FROM supplier_drafts d
                    LEFT JOIN inventree_exports e ON e.draft_id = d.draft_id
                    ORDER BY d.created_at DESC;
                    """
                ).fetchall()
            ]
            movements = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT m.movement_id, m.sku, p.name AS product_name, m.movement_type,
                           m.qty_delta, m.stock_before, m.stock_after, m.source_ref,
                           m.notes, m.created_at
                    FROM stock_movements m
                    JOIN products p ON p.sku = m.sku
                    ORDER BY m.created_at DESC
                    LIMIT 40;
                    """
                ).fetchall()
            ]
            demo_flag = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stock_movements WHERE movement_id LIKE 'MOV-DEMO-%';"
            ).fetchone()
        return {
            "ok": True,
            "window_days": analytics.get("window_days", window_days),
            "demo_history_active": bool(demo_flag and int(demo_flag["cnt"]) > 0),
            "analytics": analytics,
            "supplier_drafts": drafts,
            "stock_movements": movements,
            "discovered_tools": hub.discovered_tools,
            "mcp_trace": [t.to_dict() for t in hub.trace[-30:]],
        }

    async def owner_page(request: Request) -> HTMLResponse:
        return HTMLResponse(owner_html)

    async def owner_login(request: Request) -> JSONResponse:
        body = await request.json()
        token = str(body.get("token") or "").strip()
        expected = get_owner_token()
        if not token or not hmac.compare_digest(token, expected):
            return _unauthorized_owner()
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            key=_OWNER_COOKIE,
            value=expected,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp

    async def owner_logout(request: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=_OWNER_COOKIE, path="/")
        return resp

    async def owner_dashboard(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        try:
            window_days = int(request.query_params.get("window_days", "28"))
        except ValueError:
            window_days = 28
        payload = await _build_owner_dashboard_payload(request, window_days=window_days)
        return JSONResponse(payload)

    async def owner_create_draft(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        body = await request.json()
        sku = str(body.get("sku") or "").strip()
        if not sku:
            return JSONResponse({"ok": False, "error": "SKU is required"}, status_code=400)
        args: dict[str, Any] = {
            "sku": sku,
            "scope_token": request.app.state.hub.issue_token("supplier:draft"),
        }
        if body.get("target_stock") is not None:
            args["target_stock"] = int(body["target_stock"])
        if body.get("suggested_qty") is not None:
            args["suggested_qty_override"] = int(body["suggested_qty"])
        draft = await request.app.state.hub.call_tool(
            "supplier_comms",
            "generate_restock_draft",
            args,
        )
        if not draft.get("ok"):
            return JSONResponse(draft, status_code=400)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "draft": draft, "dashboard": dashboard})

    async def owner_mark_ordered(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        draft_id = request.path_params["draft_id"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        args: dict[str, Any] = {
            "draft_id": draft_id,
            "scope_token": request.app.state.hub.issue_token("supplier:draft"),
        }
        if body.get("ordered_qty") is not None:
            args["ordered_qty"] = int(body["ordered_qty"])
        result = await request.app.state.hub.call_tool(
            "supplier_comms",
            "mark_order_placed",
            args,
        )
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "order": result, "dashboard": dashboard})

    async def owner_export_order(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        hub: KiranaMCPHub = request.app.state.hub
        result = await hub.call_tool(
            "supplier_comms",
            "export_draft_to_inventree",
            {
                "draft_id": request.path_params["draft_id"],
                "scope_token": hub.issue_token("supplier:export"),
            },
        )
        if not result.get("ok"):
            status_code = {
                "UNKNOWN_DRAFT": 404,
                "DRAFT_NOT_PENDING": 409,
                "INVENTREE_CONFIG": 503,
                "INVENTREE_MAPPING": 422,
                "INVENTREE_CONFLICT": 409,
            }.get(result.get("error"), 502)
            return JSONResponse(result, status_code=status_code)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "export": result, "dashboard": dashboard})

    async def owner_receive_order(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        draft_id = request.path_params["draft_id"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        args: dict[str, Any] = {
            "draft_id": draft_id,
            "scope_token": request.app.state.hub.issue_token("supplier:draft"),
        }
        if body.get("received_qty") is not None:
            args["received_qty"] = int(body["received_qty"])
        if body.get("idempotency_key"):
            args["idempotency_key"] = str(body["idempotency_key"])
        result = await request.app.state.hub.call_tool(
            "supplier_comms",
            "receive_supplier_order",
            args,
        )
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "receipt": result, "dashboard": dashboard})

    async def owner_adjust_stock(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        body = await request.json()
        sku = str(body.get("sku") or "").strip()
        try:
            qty_delta = int(body.get("qty_delta"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "Invalid qty_delta"}, status_code=400)
        reason = str(body.get("reason") or "owner_adjustment").strip()
        args: dict[str, Any] = {
            "sku": sku,
            "qty_delta": qty_delta,
            "reason": reason,
            "scope_token": request.app.state.hub.issue_token("inventory:adjust"),
        }
        if body.get("idempotency_key"):
            args["idempotency_key"] = str(body["idempotency_key"])
        result = await request.app.state.hub.call_tool("inventory", "adjust_stock", args)
        if not result.get("ok"):
            return JSONResponse(result, status_code=400)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "adjustment": result, "dashboard": dashboard})

    async def owner_load_demo_history(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        demo = load_demo_analytics_history(request.app.state.db_path)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({"ok": True, "demo": demo, "dashboard": dashboard})

    async def owner_diagnostics(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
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
                    "SELECT draft_id, sku, suggested_qty, ordered_qty, received_qty, status, file_path, message FROM supplier_drafts ORDER BY created_at DESC;"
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
            Route("/owner", owner_page, methods=["GET"]),
            Route("/api/catalog", get_catalog, methods=["GET"]),
            Route("/api/state", get_state, methods=["GET"]),
            Route("/api/bag/item", bag_item, methods=["POST"]),
            Route("/api/bag/checkout", bag_checkout, methods=["POST"]),
            Route("/api/chat", chat, methods=["POST"]),
            Route("/api/reset", reset_session, methods=["POST"]),
            Route("/api/owner/login", owner_login, methods=["POST"]),
            Route("/api/owner/logout", owner_logout, methods=["POST"]),
            Route("/api/owner/dashboard", owner_dashboard, methods=["GET"]),
            Route("/api/owner/drafts", owner_create_draft, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/order", owner_mark_ordered, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/export", owner_export_order, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/receive", owner_receive_order, methods=["POST"]),
            Route("/api/owner/adjust", owner_adjust_stock, methods=["POST"]),
            Route("/api/owner/demo-history", owner_load_demo_history, methods=["POST"]),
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
