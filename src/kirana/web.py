"""Customer Kirana Storefront Starlette application."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from decimal import Decimal, InvalidOperation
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

from kirana import accounts
from kirana.agent import KiranaAgent, checkout_decision
from kirana.cloud_config import PersistenceError, cloud_enabled, validate_web_config
from kirana.db import get_connection, init_schema, load_demo_analytics_history, seed_database
from kirana.mcp_hub import KiranaMCPHub
from kirana.portal_state import checkout_alias, load_shopper, order_history, read_order, save_shopper
from kirana.product_photos import MAX_PHOTO_BYTES, PHOTO_MEDIA_TYPES, product_photo_path
from kirana.storefront import (
    ShopperSession,
    assistant_status_label,
    execute_bag_checkout,
    run_reorder_automation,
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
_CUSTOMER_COOKIE = "kirana_customer_v2"
_OWNER_ACCOUNT_COOKIE = "kirana_owner_v2"


def _same_origin(request: Request, *, legacy: bool = False) -> bool:
    origin = request.headers.get("origin")
    scheme = "https" if os.environ.get("K_SERVICE") else request.url.scheme
    if origin is not None:
        return origin == f"{scheme}://{request.url.netloc}"
    return legacy or request.headers.get("X-Kirana-Request") == "1"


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


async def _read_json(request: Request, limit: int = 8192) -> dict[str, Any]:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send a JSON object.")
    try:
        raw = b"".join([chunk async for chunk in _limited_product_body(request, limit)])
        body = json.loads(raw)
        json.dumps(body, ensure_ascii=False).encode("utf-8")
    except ProductUploadTooLarge:
        raise HTTPException(413, "Request is too large.") from None
    except (ValueError, RecursionError):
        raise HTTPException(422, "Send a valid JSON object.") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "Send a JSON object.")
    return body


def _quantity(value: Any) -> int:
    if type(value) is not int or not -10000 <= value <= 10000:
        raise HTTPException(422, "Send a whole quantity of at most 10,000.")
    return value


def _load_storefront_html() -> str:
    return (_TEMPLATES_DIR / "storefront.html").read_text(encoding="utf-8")


def _load_owner_html() -> str:
    return (_TEMPLATES_DIR / "owner.html").read_text(encoding="utf-8")


def create_app(
    db_path: Path | str | None = None,
    drafts_dir: Path | str | None = None,
    *,
    legacy_demo: bool | None = None,
) -> Starlette:
    """Create the FastAPI storefront with the existing MCP tool routes."""
    validate_web_config()
    cloud = cloud_enabled()
    legacy_demo = (os.environ.get("KIRANA_LEGACY_DEMO") == "1") if legacy_demo is None else legacy_demo
    if cloud and legacy_demo:
        raise RuntimeError("Legacy demo mode is only available with local SQLite.")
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
                        conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone()
                    break
                except PersistenceError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.25 * 2**attempt)
        else:
            if legacy_demo and resolved_db.exists():
                with closing(get_connection(resolved_db)) as conn:
                    init_schema(conn)
                    if conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                        raise RuntimeError("Use a separate local database for the legacy demo.")
            await run_in_threadpool(seed_database, resolved_db, reset=not resolved_db.exists())
        async with KiranaMCPHub(db_path=resolved_db, drafts_dir=resolved_drafts) as hub:
            app.state.hub = hub
            app.state.db_path = resolved_db
            app.state.sessions = {}
            app.state.shopper_locks = [asyncio.Lock() for _ in range(128)]
            yield

    def _demo_session(request: Request) -> tuple[ShopperSession, bool]:
        sessions: dict[str, ShopperSession] = request.app.state.sessions
        sid = request.cookies.get(_SESSION_COOKIE) or request.headers.get("X-Session-Id")
        if sid and sid in sessions:
            return sessions[sid], False
        sid = secrets.token_urlsafe(18)
        if len(sessions) >= 256:
            sessions.pop(next(iter(sessions)))
        sessions[sid] = ShopperSession(session_id=sid, agent=KiranaAgent(hub=request.app.state.hub))
        return sessions[sid], True

    def _attach_demo_cookie(response: Response, session: ShopperSession, is_new: bool) -> None:
        if legacy_demo and is_new:
            response.set_cookie(_SESSION_COOKIE, session.session_id, httponly=True, samesite="strict")

    def _secure_cookie(request: Request) -> bool:
        return cloud or request.url.scheme == "https"

    def _account_cookie(request: Request, role: str) -> str:
        name = _OWNER_ACCOUNT_COOKIE if role == "owner" else _CUSTOMER_COOKIE
        return f"__Host-{name}" if _secure_cookie(request) else name

    async def _principal(request: Request, role: str) -> dict[str, Any] | None:
        token = request.cookies.get(_account_cookie(request, role), "")
        if not token:
            return None
        account = await run_in_threadpool(accounts.resolve_session, resolved_db, token)
        return account if account and account["role"] == role else None

    def _public_account(account: dict[str, Any] | None) -> dict[str, Any] | None:
        if account is None:
            return None
        return {key: account[key] for key in ("email", "name", "role")}

    def _apply_receipt(session: ShopperSession, order: dict[str, Any], cart_cycle: str) -> None:
        agent = session.agent
        agent._clear_session_order()
        agent.state = "COMPLETED"
        agent.last_order = order
        agent.last_idempotency_key = cart_cycle
        session.last_order = order
        session.last_checkout_key = cart_cycle
        session.bag_quote = None

    @asynccontextmanager
    async def _shopper(request: Request, *, write: bool = False):
        if legacy_demo:
            session, is_new = _demo_session(request)
            async with session.lock:
                yield session, is_new
            return
        customer_id = request.state.account["account_id"]
        lock = request.app.state.shopper_locks[hash(customer_id) % 128]
        async with lock:
            session, version, cart_cycle = await run_in_threadpool(
                load_shopper, resolved_db, request.app.state.hub, customer_id,
            )
            unsettled_cycle = cart_cycle if session.agent.cart else None
            if unsettled_cycle:
                order = await run_in_threadpool(
                    read_order, resolved_db, cart_cycle, customer_id=customer_id, by_retry_key=True,
                )
                if order:
                    _apply_receipt(session, order, cart_cycle)
                    unsettled_cycle = None
            yield session, False
            if write:
                if session.last_checkout_key == unsettled_cycle and not session.agent.cart and session.last_order:
                    unsettled_cycle = None  # This request successfully finished the checkout itself.
                await run_in_threadpool(save_shopper, resolved_db, session, version, unsettled_cycle=unsettled_cycle)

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
        resp = HTMLResponse(storefront_html)
        if legacy_demo:
            session, is_new = _demo_session(request)
            _attach_demo_cookie(resp, session, is_new)
        return resp

    async def get_catalog(request: Request) -> JSONResponse:
        q = request.query_params.get("q", "")[:200]
        category = request.query_params.get("category", "")[:100]
        return JSONResponse(await run_in_threadpool(load_customer_catalog, resolved_db, query=q, category=category))

    async def get_state(request: Request) -> JSONResponse:
        async with _shopper(request) as (session, is_new):
            retry_key = request.headers.get("X-Checkout-Retry", "")
            if not legacy_demo and _CHECKOUT_KEY.fullmatch(retry_key):
                customer_id = session.agent.customer_id
                key = await run_in_threadpool(checkout_alias, resolved_db, customer_id, retry_key)
                if key:
                    order = await run_in_threadpool(read_order, resolved_db, key, customer_id=customer_id, by_retry_key=True)
                    if order:
                        session.last_order = order
            resp = JSONResponse(_build_customer_state(request.app.state, session))
            _attach_demo_cookie(resp, session, is_new)
            return resp

    async def bag_item(request: Request) -> JSONResponse:
        body = await _read_json(request)
        sku = body.get("sku")
        if not isinstance(sku, str) or not sku.strip() or len(sku) > 100:
            raise HTTPException(422, "Product identifier is required.")
        sku = sku.strip()
        quantity, delta = body.get("quantity"), body.get("delta")
        if (quantity is None) == (delta is None):
            raise HTTPException(422, "Send either quantity or delta.")
        quantity = _quantity(quantity) if quantity is not None else None
        delta = _quantity(delta) if delta is not None else None
        if quantity is not None and quantity < 0:
            raise HTTPException(422, "Quantity cannot be negative.")
        async with _shopper(request, write=True) as (session, is_new):
            agent = session.agent
            if sku not in agent.cart and len(agent.cart) >= 50:
                raise HTTPException(422, "A bag can contain up to 50 products.")
            ok, status_code, err_msg = await update_bag_item(agent.hub, session, sku=sku, quantity=quantity, delta=delta)
            if ok:
                agent.checkout_cycle_key = secrets.token_urlsafe(24)
                payload = _build_customer_state(request.app.state, session)
            else:
                payload = {"error": err_msg}
            resp = JSONResponse(payload, status_code=status_code)
            _attach_demo_cookie(resp, session, is_new)
            return resp

    async def bag_checkout(request: Request) -> JSONResponse:
        requested_key: str | None = None
        if not legacy_demo or request.headers.get("content-type"):
            body = await _read_json(request)
            requested_key = body.get("idempotency_key")
            if requested_key is not None and (not isinstance(requested_key, str) or not _CHECKOUT_KEY.fullmatch(requested_key)):
                raise HTTPException(422, "Invalid checkout key.")
        async with _shopper(request, write=True) as (session, is_new):
            agent = session.agent
            hub = request.app.state.hub
            order = None
            if not legacy_demo:
                customer_id = agent.customer_id
                cycle = agent.checkout_cycle_key
                if requested_key:
                    key = await run_in_threadpool(checkout_alias, resolved_db, customer_id, requested_key)
                    if key is None and (agent.cart or session.last_order):
                        key = await run_in_threadpool(checkout_alias, resolved_db, customer_id, requested_key, cycle)
                    if key:
                        order = await run_in_threadpool(read_order, resolved_db, key, customer_id=customer_id, by_retry_key=True)
                    if key and key != cycle and order is None:
                        raise HTTPException(409, "This checkout request belongs to a previous bag. Review your bag and retry.")
                requested_key = cycle
            if order:
                ok, status_code, err_msg = True, 200, None
            else:
                ok, status_code, err_msg, order = await execute_bag_checkout(hub, session, requested_key=requested_key)
            if not legacy_demo:
                accounts.audit_security("checkout", "success" if ok else "conflict" if status_code == 409 else "failed")
            state_payload = _build_customer_state(request.app.state, session)
            if not ok:
                resp = JSONResponse({"error": err_msg, "state": state_payload}, status_code=status_code)
            else:
                resp = JSONResponse({"ok": True, "order": order, "state": state_payload})
            _attach_demo_cookie(resp, session, is_new)
            return resp

    async def chat(request: Request) -> JSONResponse:
        body = await _read_json(request)
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            raise HTTPException(400, "Please enter a message.")
        message = message.strip()
        if len(message) > 1000:
            raise HTTPException(422, "Please enter at most 1,000 characters.")

        async with _shopper(request, write=True) as (session, is_new):
            agent = session.agent
            original_cart = {sku: item["quantity"] for sku, item in agent.cart.items()}
            if agent.state == "AWAITING_CONFIRMATION":
                if legacy_demo:
                    decision = (await agent.nlu.parse(message, state=agent.state)).intent
                else:
                    decision = checkout_decision(message)
                if decision not in ("confirm_order", "cancel_order"):
                    agent.state = "COLLECTING"
                    agent.pending_quote = None
                    agent.pending_idempotency_key = None

            session.messages.append({"role": "user", "text": message})
            result = await agent.handle_message(message)
            if not legacy_demo and len(agent.cart) > 50:
                raise HTTPException(422, "A bag can contain up to 50 products.")
            reply_text = format_customer_reply(agent, result)[:2000]
            session.messages.append({"role": "assistant", "text": reply_text})
            del session.messages[:-32]

            if result.order and result.order.get("ok"):
                session.last_order = sanitize_order_confirmation(result.order)
                session.last_checkout_key = agent.last_idempotency_key
                session.pending_checkout_key = None
                session.bag_quote = None
                if not legacy_demo and not result.order.get("already_processed"):
                    await run_reorder_automation(request.app.state.hub, result.order)
            else:
                if {sku: item["quantity"] for sku, item in agent.cart.items()} != original_cart:
                    agent.checkout_cycle_key = secrets.token_urlsafe(24)
                    if agent.pending_idempotency_key:
                        agent.pending_idempotency_key = agent.checkout_cycle_key
                if agent.cart and session.last_order is not None:
                    session.last_order = None
                    session.last_checkout_key = None
                await refresh_bag_quote(agent.hub, session)
            if result.blocked_injection and not legacy_demo:
                accounts.audit_security("agent", "denied")
            resp = JSONResponse({"reply": reply_text, "state": _build_customer_state(request.app.state, session)})
            _attach_demo_cookie(resp, session, is_new)
            return resp

    async def reset_session(request: Request) -> JSONResponse:
        async with _shopper(request, write=True) as (session, is_new):
            session.agent = KiranaAgent(hub=session.agent.hub, customer_id=session.agent.customer_id)
            session.agent.checkout_cycle_key = secrets.token_urlsafe(24)
            session.messages.clear()
            session.bag_quote = None
            session.pending_checkout_key = None
            session.last_checkout_key = None
            session.last_order = None
            resp = JSONResponse({"ok": True, "state": _build_customer_state(request.app.state, session)})
            _attach_demo_cookie(resp, session, is_new)
            return resp

    def _is_owner_authenticated(request: Request) -> bool:
        if not legacy_demo:
            principal = getattr(request.state, "account", None)
            return bool(principal and principal["role"] == "owner")
        return verify_owner_auth(request.headers.get("Authorization"), request.cookies.get(_OWNER_COOKIE))

    def _unauthorized_owner() -> JSONResponse:
        return JSONResponse(
            {"error": "Unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    async def owner_save_product(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        if not _same_origin(request, legacy=legacy_demo):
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

    async def _rate_identity(scope: str, identity: str, limit: int, window: int) -> bool:
        allowed = await run_in_threadpool(accounts.allow_rate, resolved_db, scope, identity, limit, window)
        if not allowed:
            accounts.audit_security("rate_limit", "limited")
        return allowed

    def _rate_limited(seconds: int) -> JSONResponse:
        return JSONResponse({"error": "Too many requests. Try again later."}, status_code=429,
                            headers={"Retry-After": str(seconds)})

    async def _authenticate(request: Request, role: str, *, register: bool = False) -> JSONResponse:
        action = "register" if register else "owner_login" if role == "owner" else "login"
        body = await _read_json(request, limit=4096)
        source = request.client.host if request.client else "unknown"
        email, password, name = body.get("email"), body.get("password"), body.get("name")
        if not isinstance(email, str) or not isinstance(password, str) or (name is not None and not isinstance(name, str)):
            return JSONResponse({"error": "Enter an email and password as text."}, status_code=422)
        email_key = email.strip().casefold()[:254] if isinstance(email, str) else "invalid"
        if not await _rate_identity(f"{action}:peer", source, 12 if register else 35, 600):
            return _rate_limited(600)
        if not await _rate_identity(f"{action}:email", email_key, 6, 600):
            return _rate_limited(600)
        if register:
            try:
                user = await run_in_threadpool(accounts.register_customer, resolved_db, email, password, name or None)
            except accounts.AccountExists:
                accounts.audit_security(action, "conflict")
                return JSONResponse({"error": "Could not create account. If you already registered, sign in."}, status_code=409)
            except accounts.AccountInputError as exc:
                accounts.audit_security(action, "invalid")
                return JSONResponse({"error": str(exc)}, status_code=422)
        else:
            user = await run_in_threadpool(accounts.authenticate, resolved_db, email, password, role)
            if not user:
                accounts.audit_security(action, "denied")
                return JSONResponse({"error": "Invalid email or password."}, status_code=401)
        cookie = _account_cookie(request, role)
        old_token = request.cookies.get(cookie)
        if old_token:
            await run_in_threadpool(accounts.revoke_session, resolved_db, old_token)
        max_age = (8 * 3600) if role == "owner" else (7 * 86400)
        try:
            token = await run_in_threadpool(accounts.issue_session, resolved_db, user, max_age=max_age)
        except accounts.AccountInputError:
            accounts.audit_security(action, "denied")
            return JSONResponse({"error": "Credentials changed. Please sign in again."}, status_code=401)
        resp = JSONResponse({"ok": True, "user": _public_account(user)}, status_code=201 if register else 200)
        resp.set_cookie(cookie, token, max_age=max_age, secure=_secure_cookie(request), httponly=True, samesite="strict")
        accounts.audit_security(action, "success")
        return resp

    async def customer_register(request: Request) -> JSONResponse:
        if legacy_demo:
            raise HTTPException(404)
        return await _authenticate(request, "customer", register=True)

    async def customer_login(request: Request) -> JSONResponse:
        if legacy_demo:
            raise HTTPException(404)
        return await _authenticate(request, "customer")

    async def customer_auth_session(request: Request) -> JSONResponse:
        account = None if legacy_demo else await _principal(request, "customer")
        return JSONResponse({"user": _public_account(account), "legacy_demo": legacy_demo})

    async def _logout(request: Request, role: str) -> JSONResponse:
        cookie = _account_cookie(request, role)
        token = request.cookies.get(cookie)
        if token:
            await run_in_threadpool(accounts.revoke_session, resolved_db, token)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(cookie, secure=_secure_cookie(request), httponly=True, samesite="strict")
        accounts.audit_security("owner_logout" if role == "owner" else "logout", "success")
        return resp

    async def customer_logout(request: Request) -> JSONResponse:
        return await _logout(request, "customer")

    async def owner_login(request: Request) -> JSONResponse:
        if not legacy_demo:
            return await _authenticate(request, "owner")
        body = await _read_json(request)
        token = str(body.get("token") or "").strip()
        expected = get_owner_token()
        if not token or not hmac.compare_digest(token.encode(), expected.encode()):
            return _unauthorized_owner()
        resp = JSONResponse({"ok": True})
        resp.set_cookie(_OWNER_COOKIE, expected, httponly=True, samesite="strict")
        return resp

    async def owner_logout(request: Request) -> JSONResponse:
        if not legacy_demo:
            return await _logout(request, "owner")
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(_OWNER_COOKIE, path="/", httponly=True, samesite="strict")
        return resp

    async def owner_auth_session(request: Request) -> JSONResponse:
        account = None if legacy_demo else await _principal(request, "owner")
        return JSONResponse({"user": _public_account(account), "legacy_demo": legacy_demo})

    async def sales_list(request: Request) -> JSONResponse:
        owner = request.url.path.startswith("/api/owner/")
        if owner and not _is_owner_authenticated(request):
            return _unauthorized_owner()
        customer_id = None if owner else request.state.account["account_id"]
        offset = request.query_params.get("offset", "0")
        if not re.fullmatch(r"[0-9]{1,6}", offset):
            raise HTTPException(422, "Invalid order offset.")
        rows = await run_in_threadpool(order_history, resolved_db, customer_id, int(offset))
        return JSONResponse({"orders": rows, "next_offset": int(offset) + len(rows) if len(rows) == 50 else None})

    async def sales_detail(request: Request) -> JSONResponse:
        owner = request.url.path.startswith("/api/owner/")
        if owner and not _is_owner_authenticated(request):
            return _unauthorized_owner()
        customer_id = None if owner else request.state.account["account_id"]
        order = await run_in_threadpool(read_order, resolved_db, request.path_params["order_id"], customer_id=customer_id)
        if not order:
            if not owner:
                accounts.audit_security("customer_access", "denied")
            raise HTTPException(404, "Order not found.")
        return JSONResponse({"order": order})

    async def owner_update_price(request: Request) -> JSONResponse:
        if not _is_owner_authenticated(request):
            return _unauthorized_owner()
        body = await _read_json(request)
        try:
            price = Decimal(str(body.get("unit_price")))
            if not price.is_finite() or not Decimal(0) <= price <= Decimal("1000000") or price != price.quantize(Decimal("0.01")):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise HTTPException(422, "Enter a price from ₹0 to ₹1,000,000 with at most two decimal places.") from None
        sku = request.path_params["sku"]
        with closing(get_connection(resolved_db)) as conn:
            changed = conn.execute("UPDATE products SET unit_price = ? WHERE sku = ?", (float(price), sku)).rowcount
        if not changed:
            raise HTTPException(404, "Product not found.")
        return JSONResponse({"ok": True, "dashboard": await _build_owner_dashboard_payload(request)})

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
        if not legacy_demo:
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
            Route("/api/customer/state", get_state, methods=["GET"]),
            Route("/api/auth/session", customer_auth_session, methods=["GET"]),
            Route("/api/auth/register", customer_register, methods=["POST"]),
            Route("/api/auth/login", customer_login, methods=["POST"]),
            Route("/api/auth/logout", customer_logout, methods=["POST"]),
            Route("/api/customer/orders", sales_list, methods=["GET"]),
            Route("/api/customer/orders/{order_id}", sales_detail, methods=["GET"]),
            Route("/api/customer/orders/{order_id}/invoice", sales_detail, methods=["GET"]),
            Route("/api/bag/item", bag_item, methods=["POST"]),
            Route("/api/bag/checkout", bag_checkout, methods=["POST"]),
            Route("/api/chat", chat, methods=["POST"]),
            Route("/api/reset", reset_session, methods=["POST"]),
            Route("/api/owner/login", owner_login, methods=["POST"]),
            Route("/api/owner/session", owner_auth_session, methods=["GET"]),
            Route("/api/owner/sales", sales_list, methods=["GET"]),
            Route("/api/owner/sales/{order_id}", sales_detail, methods=["GET"]),
            Route("/api/owner/products/{sku}/price", owner_update_price, methods=["POST"]),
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
    @app.middleware("http")
    async def protect_routes(request: Request, call_next) -> Response:
        path = request.url.path
        unsafe = request.method not in {"GET", "HEAD", "OPTIONS"}
        response = None
        try:
            if path.startswith("/api/") and unsafe and not _same_origin(request, legacy=legacy_demo):
                accounts.audit_security("csrf", "denied")
                response = JSONResponse({"error": "Open the storefront directly to continue."}, status_code=403)
            elif path.startswith("/api/owner/") and path not in {
                "/api/owner/login", "/api/owner/logout", "/api/owner/session",
            }:
                if not legacy_demo:
                    request.state.account = await _principal(request, "owner")
                if not _is_owner_authenticated(request):
                    accounts.audit_security("owner_access", "denied")
                    response = _unauthorized_owner()
            elif path.startswith(("/api/customer/", "/api/bag/")) or path in {"/api/state", "/api/chat", "/api/reset"}:
                if not legacy_demo or path.startswith("/api/customer/"):
                    request.state.account = None if legacy_demo else await _principal(request, "customer")
                    if request.state.account is None:
                        accounts.audit_security("customer_access", "denied")
                        response = JSONResponse({"error": "Sign in to continue."}, status_code=401)
                    elif path in {"/api/chat", "/api/bag/checkout"} and unsafe:
                        scope, limit = ("chat", 30) if path == "/api/chat" else ("checkout", 20)
                        if not await _rate_identity(scope, request.state.account["account_id"], limit, 60):
                            response = _rate_limited(60)
            if response is None:
                response = await call_next(request)
            if unsafe and path.startswith("/api/owner/") and path not in {"/api/owner/login", "/api/owner/logout"}:
                if response.status_code < 300:
                    accounts.audit_security("owner_action", "success")
        except PersistenceError as exc:
            response = await store_unavailable(request, exc)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if cloud:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if path.startswith("/api/") or path == "/owner":
            response.headers["Cache-Control"] = "no-store"
        if path in {"/", "/owner"}:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            )
        return response

    return app


def main() -> None:
    app = create_app()
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
