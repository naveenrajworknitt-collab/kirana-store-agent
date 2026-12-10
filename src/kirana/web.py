"""Customer Kirana Storefront Starlette application."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from kirana.agent import KiranaAgent
from kirana.cloud_config import PersistenceError, cloud_enabled, validate_web_config
from kirana.db import get_connection, load_demo_analytics_history, seed_database
from kirana.mcp_hub import KiranaMCPHub
from kirana.product_photos import MAX_PHOTO_BYTES, PHOTO_MEDIA_TYPES, product_photo_path
from kirana.storefront import (
    ShopperSession,
    assistant_status_label,
    execute_bag_checkout,
    format_customer_reply,
    get_owner_token,
    load_customer_catalog,
    refresh_bag_quote,
    sanitize_order_confirmation,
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
_PRODUCT_FIELDS_LIMIT = 16 * 1024
_CHECKOUT_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHOPPER_ID = re.compile(r"[A-Za-z0-9_-]{24}")


def _sign(value: str) -> str:
    return hmac.digest(get_owner_token().encode(), value.encode(), "sha256").hex()


def _authenticated_cloud_cookie(cookie: str, purpose: str) -> str | None:
    value, separator, signature = cookie.partition(".")
    if separator and hmac.compare_digest(signature.encode(), _sign(f"{purpose}:{value}").encode()):
        return value
    return None


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    scheme = "https" if os.environ.get("K_SERVICE") else request.url.scheme
    return not origin or origin == f"{scheme}://{request.url.netloc}"


def _saved_order(db_path: Path, key: str) -> dict[str, Any] | None:
    with closing(get_connection(db_path)) as conn:
        order = conn.execute("SELECT * FROM customer_orders WHERE idempotency_key = ?", (key,)).fetchone()
        if order is None:
            return None
        items = conn.execute(
            "SELECT * FROM customer_order_items WHERE order_id = ? ORDER BY id", (order["order_id"],)
        ).fetchall()
    return sanitize_order_confirmation({
        **dict(order), "ok": True, "already_processed": True, "items": [dict(row) for row in items],
    })


class ProductUploadTooLarge(MultiPartException):
    pass


async def _limited_product_body(request: Request, limit: int) -> AsyncGenerator[bytes, None]:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise ProductUploadTooLarge("Upload a photo up to 5 MB.")
        yield chunk


async def _read_product_request(request: Request) -> tuple[dict[str, Any], str | None]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    try:
        if content_type == "application/json":
            body = json.loads(b"".join([chunk async for chunk in _limited_product_body(request, _PRODUCT_FIELDS_LIMIT)]))
            if not isinstance(body, dict):
                raise HTTPException(422, "Send product details as an object.")
            return body, None
        if content_type != "multipart/form-data":
            raise HTTPException(415, "Send product details as JSON or a multipart form.")
        form = await MultiPartParser(
            request.headers, _limited_product_body(request, MAX_PHOTO_BYTES + _PRODUCT_FIELDS_LIMIT),
            max_files=1, max_fields=12, max_part_size=1024,
        ).parse()
        try:
            fields = {}
            photo_data = None
            for key, value in form.multi_items():
                if isinstance(value, UploadFile):
                    if key != "photo":
                        raise HTTPException(422, "Use the photo field for the image.")
                    if not value.filename and value.size == 0:
                        continue
                    data = await value.read(MAX_PHOTO_BYTES + 1)
                    if len(data) > MAX_PHOTO_BYTES:
                        raise ProductUploadTooLarge("Upload a photo up to 5 MB.")
                    photo_data = base64.b64encode(data).decode("ascii")
                elif value != "":
                    fields[key] = value
            return fields, photo_data
        finally:
            await form.close()
    except ProductUploadTooLarge as exc:
        raise HTTPException(413, exc.message) from None
    except (MultiPartException, ValueError):
        raise HTTPException(422, "Could not read the product details or photo.") from None


def _load_storefront_html() -> str:
    return (_TEMPLATES_DIR / "storefront.html").read_text(encoding="utf-8")


def _load_owner_html() -> str:
    return (_TEMPLATES_DIR / "owner.html").read_text(encoding="utf-8")


def create_app(
    db_path: Path | str | None = None,
    drafts_dir: Path | str | None = None,
) -> Starlette:
    """Create the FastAPI storefront with the existing MCP tool routes."""
    validate_web_config()
    cloud = cloud_enabled()
    shopper_cookie = "__Host-kirana_session" if cloud else _SESSION_COOKIE
    owner_cookie = "__Host-kirana_owner" if cloud else _OWNER_COOKIE
    resolved_db = Path(db_path or os.environ.get("KIRANA_DB_PATH") or "data/kirana.db")
    resolved_drafts = Path(drafts_dir or os.environ.get("KIRANA_DRAFTS_DIR") or "data/supplier_drafts")
    storefront_html = _load_storefront_html()
    owner_html = _load_owner_html()

    @asynccontextmanager
    async def lifespan(app: Starlette):
        if cloud:
            for attempt in range(3):
                try:
                    with closing(get_connection(resolved_db)) as conn:
                        # A live store starts empty. Checkout needs a guest customer record.
                        if not conn.execute("SELECT 1 FROM customers WHERE customer_id = 'cust_ravi'").fetchone():
                            conn.execute("INSERT OR IGNORE INTO customers VALUES ('cust_ravi', 'Guest shopper', '')")
                    break
                except PersistenceError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.25 * 2**attempt)
        else:
            seed_database(resolved_db, reset=not resolved_db.exists())
        async with KiranaMCPHub(db_path=resolved_db, drafts_dir=resolved_drafts) as hub:
            app.state.hub = hub
            app.state.db_path = resolved_db
            app.state.sessions = {}
            yield

    def _get_or_create_session(request: Request) -> tuple[ShopperSession, bool]:
        sessions: dict[str, ShopperSession] = request.app.state.sessions
        if cloud:
            sid = _authenticated_cloud_cookie(request.cookies.get(shopper_cookie, ""), "shopper")
            if sid and not _SHOPPER_ID.fullmatch(sid):
                sid = None
        else:
            sid = request.cookies.get(shopper_cookie) or request.headers.get("X-Session-Id")
        is_new = False
        if not sid or sid not in sessions:
            sid = sid if cloud and sid else secrets.token_urlsafe(18)
            if cloud and len(sessions) >= 256:
                sessions.pop(next(iter(sessions)))
            sessions[sid] = ShopperSession(
                session_id=sid,
                agent=KiranaAgent(hub=request.app.state.hub),
            )
            is_new = True
        return sessions[sid], is_new

    def _attach_session_cookie(response: HTMLResponse | JSONResponse, session: ShopperSession, is_new: bool) -> None:
        if is_new:
            response.set_cookie(
                key=shopper_cookie,
                value=f"{session.session_id}.{_sign('shopper:' + session.session_id)}" if cloud else session.session_id,
                httponly=True,
                secure=cloud,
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
            retry_key = request.headers.get("X-Checkout-Retry", "")
            if cloud and _CHECKOUT_KEY.fullmatch(retry_key) and not session.last_order:
                key = _sign(f"checkout:{session.session_id}:{retry_key}")
                session.last_order = _saved_order(request.app.state.db_path, key)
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

        if cloud and requested_key:
            if not _CHECKOUT_KEY.fullmatch(requested_key):
                return JSONResponse({"error": "Invalid checkout key."}, status_code=422)
            requested_key = _sign(f"checkout:{session.session_id}:{requested_key}")
        async with session.lock:
            order = _saved_order(request.app.state.db_path, requested_key) if cloud and requested_key else None
            if order:
                session.last_order = order
                ok, status_code, err_msg = True, 200, None
            else:
                ok, status_code, err_msg, order = await execute_bag_checkout(
                    request.app.state.hub, session, requested_key=requested_key,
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
        if cloud and len(message) > 1000:
            return JSONResponse({"error": "Please enter at most 1,000 characters."}, status_code=422)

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
            if cloud:
                del session.messages[:-32]

            if result.order and result.order.get("ok"):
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
        cookie = request.cookies.get(owner_cookie)
        if cloud:
            if request.method != "GET" and not _same_origin(request):
                return False
            if verify_owner_auth(request.headers.get("Authorization")):
                return True
            expiry = _authenticated_cloud_cookie(cookie or "", "owner")
            return bool(expiry and expiry.isascii() and expiry.isdecimal() and int(expiry) > time.time())
        return verify_owner_auth(
            request.headers.get("Authorization"),
            cookie,
        )

    def _unauthorized_owner() -> JSONResponse:
        return JSONResponse(
            {"error": "Unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    async def owner_save_product(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        if not _same_origin(request):
            return JSONResponse({"ok": False, "message": "Open the owner dashboard to save a product."}, status_code=403)
        try:
            fields, photo_data = await _read_product_request(request)
        except HTTPException as exc:
            field = {"field": "photo"} if exc.status_code == 413 else {}
            return JSONResponse({"ok": False, "message": exc.detail, **field}, status_code=exc.status_code)

        hub: KiranaMCPHub = request.app.state.hub
        args: dict[str, Any] = {"scope_token": hub.issue_token("inventory:product")}
        sku = request.path_params.get("sku")
        if sku is not None:
            if photo_data is None:
                return JSONResponse(
                    {"ok": False, "field": "photo", "message": "Choose a photo to upload."}, status_code=422,
                )
            tool_name = "set_product_photo"
            args["sku"] = sku
        else:
            tool_name = "create_product"
            args["product"] = fields
        if photo_data is not None:
            args["photo_data"] = photo_data

        result = await hub.call_tool("inventory", tool_name, args)
        if not result.get("ok"):
            status_code = {
                "DUPLICATE_SKU": 409, "UNKNOWN_SKU": 404, "PHOTO_TOO_LARGE": 413,
                "PHOTO_STORAGE_ERROR": 500, "INVALID_PHOTO": 422, "INVALID_PRODUCT": 422,
            }.get(result.get("error"), 500)
            return JSONResponse(result, status_code=status_code)
        dashboard = await _build_owner_dashboard_payload(request)
        return JSONResponse({**result, "dashboard": dashboard}, status_code=200 if sku else 201)

    async def get_product_photo(request: Request) -> Response:
        path = product_photo_path(request.path_params["filename"], request.app.state.db_path)
        if path is None:
            raise HTTPException(404)
        if cloud:
            from kirana.cloud_photos import download

            data = await run_in_threadpool(download, path.name)
            if data is None:
                raise HTTPException(404)
            return Response(data, media_type=PHOTO_MEDIA_TYPES[path.suffix], headers={
                "X-Content-Type-Options": "nosniff", "Cache-Control": "public, max-age=86400, immutable",
            })
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type=PHOTO_MEDIA_TYPES[path.suffix], headers={"X-Content-Type-Options": "nosniff"})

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
        try:
            body = await request.json()
        except ValueError:
            return _unauthorized_owner()
        if not isinstance(body, dict):
            return _unauthorized_owner()
        token = str(body.get("token") or "").strip()
        expected = get_owner_token()
        if not token or not hmac.compare_digest(token.encode(), expected.encode()):
            return _unauthorized_owner()
        resp = JSONResponse({"ok": True})
        expires = str(int(time.time()) + 8 * 3600)
        resp.set_cookie(
            key=owner_cookie,
            value=f"{expires}.{_sign('owner:' + expires)}" if cloud else expected,
            httponly=True,
            secure=cloud,
            max_age=8 * 3600 if cloud else None,
            samesite="lax",
            path="/",
        )
        return resp

    async def owner_logout(request: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=owner_cookie, path="/", secure=cloud, httponly=True)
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
        if cloud:
            return JSONResponse({"ok": False, "error": "Synthetic history can only be loaded in the local demo."}, status_code=409)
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
                "mcp_trace": [t.to_dict() for t in hub.trace[-256:]],
            }
        )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def store_unavailable(_request: Request, _error: PersistenceError) -> JSONResponse:
        return JSONResponse({"error": "The store is temporarily unavailable. Please retry."}, status_code=503)

    app = FastAPI(
        title="Apna Kirana", openapi_url=None,
        exception_handlers={PersistenceError: store_unavailable},
        routes=[
            Route("/healthz", health, methods=["GET"]),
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
            Route("/api/owner/products", owner_save_product, methods=["POST"]),
            Route("/api/owner/products/{sku}/photo", owner_save_product, methods=["POST"]),
            Route("/api/owner/drafts", owner_create_draft, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/order", owner_mark_ordered, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/export", owner_export_order, methods=["POST"]),
            Route("/api/owner/orders/{draft_id}/receive", owner_receive_order, methods=["POST"]),
            Route("/api/owner/adjust", owner_adjust_stock, methods=["POST"]),
            Route("/api/owner/demo-history", owner_load_demo_history, methods=["POST"]),
            Route("/api/owner/diagnostics", owner_diagnostics, methods=["GET"]),
            Route("/product-photos/{filename}", get_product_photo, methods=["GET", "HEAD"]),
            Mount("/static", app=StaticFiles(directory=str(_STATIC_DIR)), name="static"),
        ],
        lifespan=lifespan,
    )
    if cloud:
        @app.middleware("http")
        async def response_headers(request: Request, call_next) -> Response:
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            if request.url.path.startswith("/api/") or request.url.path == "/owner":
                response.headers["Cache-Control"] = "no-store"
            return response
    return app


def main() -> None:
    app = create_app()
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
