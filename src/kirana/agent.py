"""Kirana Store Agent orchestrator combining Ollama qwen2.5:7b with 4 real MCP sessions."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from kirana.llm import HinglishNLU, ParsedItem, ParsedTurn
from kirana.mcp_hub import CustomerMCPHub, KiranaMCPHub, ToolCallRecord
from kirana.security import detect_prompt_injection


def checkout_decision(user_text: str) -> Literal["confirm_order", "cancel_order"] | None:
    """Recognize a complete confirmation or decline without consulting an inference provider."""
    if "?" in user_text:
        return None
    text = " ".join(re.sub(r"[.!,]", " ", user_text.casefold()).split())
    if text in {"no", "no thanks", "nahi", "cancel", "cancel order", "rehne do", "nahi rehne do"}:
        return "cancel_order"
    if text in {"haan", "ha", "yes", "ok", "okay", "yes please", "theek hai"} or re.fullmatch(
        r"(?:(?:haan|ha|yes|ok|okay|please) )?"
        r"(?:confirm(?: (?:order|kar do))?|place (?:the )?order|(?:pack )?kar do)", text,
    ):
        return "confirm_order"
    return None


@dataclass
class PendingWorkItem:
    """Normalized item queued for resolution across MCP servers."""

    raw_text: str
    product_hint: str
    quantity: int | None
    is_history_ref: bool = False
    history_category: str | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    clarify_kind: str | None = None  # "quantity" | "product"


@dataclass
class AgentTurnResult:
    """Structured outcome returned by KiranaAgent.handle_message."""

    reply: str
    state: str
    nlu_source: str
    blocked_injection: bool = False
    quote: dict[str, Any] | None = None
    order: dict[str, Any] | None = None
    low_stock_alerts: list[dict[str, Any]] = field(default_factory=list)
    supplier_drafts: list[dict[str, Any]] = field(default_factory=list)
    mcp_calls_this_turn: list[ToolCallRecord] = field(default_factory=list)


class KiranaAgent:
    """Stateful Hinglish Kirana store agent backed by four MCP ClientSessions."""

    def __init__(
        self,
        hub: KiranaMCPHub | CustomerMCPHub,
        nlu: HinglishNLU | None = None,
        customer_id: str | None = None,
    ) -> None:
        self.hub = hub
        self.nlu = nlu or HinglishNLU()
        if isinstance(hub, CustomerMCPHub):
            if customer_id is not None and customer_id != hub.customer_id:
                raise ValueError("Agent identity must match its customer tool scope.")
            self.customer_id = hub.customer_id
        else:
            self.customer_id = customer_id or "cust_ravi"
        self.state = "COLLECTING"
        self.cart: dict[str, dict[str, Any]] = {}
        self.queue: list[PendingWorkItem] = []
        self.pending_clarification: PendingWorkItem | None = None
        self.pending_substitute: dict[str, Any] | None = None
        self.pending_quote: dict[str, Any] | None = None
        self.pending_idempotency_key: str | None = None
        self.last_idempotency_key: str | None = None
        self.last_order: dict[str, Any] | None = None
        self.checkout_cycle_key: str | None = None
        self.checkout_cart_revision: int | None = None

    def _add_to_cart(self, product: dict[str, Any], quantity: int) -> None:
        sku = product["sku"]
        if sku in self.cart:
            self.cart[sku]["quantity"] += quantity
        else:
            self.cart[sku] = {
                "sku": sku,
                "name": product["name"],
                "unit": product["unit"],
                "unit_price": float(product["unit_price"]),
                "quantity": quantity,
                "pack_size_label": product.get("pack_size_label"),
                "photo_filename": product.get("photo_filename"),
            }

    def _clear_session_order(self) -> None:
        self.cart.clear()
        self.queue.clear()
        self.pending_clarification = None
        self.pending_substitute = None
        self.pending_quote = None
        self.pending_idempotency_key = None

    async def handle_message(self, user_text: str) -> AgentTurnResult:
        """Process one customer utterance and return reply plus live MCP trace slice."""
        scoped = isinstance(self.hub, CustomerMCPHub)
        if scoped:
            self.hub.trace.clear()
        trace_start = len(self.hub.trace)

        flagged, reason = detect_prompt_injection(user_text)
        if flagged:
            return AgentTurnResult(
                reply=(
                    f"Security guard blocked this request ({reason}). "
                    "Store prices come strictly from inventory and checkout always requires normal confirmation."
                ),
                state=self.state,
                nlu_source="security-guard",
                blocked_injection=True,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        decision = checkout_decision(user_text) if scoped else None
        if scoped and (self.state == "AWAITING_CONFIRMATION" or (self.state == "COMPLETED" and decision)):
            parsed = ParsedTurn(intent=decision or "other", source="rule-guard")
        else:
            parsed = await self.nlu.parse(user_text, state=self.state, context_hint=self._build_context_hint())

        if (
            self.state == "COMPLETED" and parsed.intent == "confirm_order" and self.last_idempotency_key
            and (not scoped or decision == "confirm_order")
        ):
            replay = await self._checkout(
                [
                    {"sku": item["sku"], "quantity": item["quantity"]}
                    for item in (self.last_order or {}).get("items", [])
                ],
                self.last_idempotency_key,
            )
            if not replay.get("ok"):
                return AgentTurnResult(
                    reply="Could not recover the previous receipt. Please try again.", state=self.state,
                    nlu_source=parsed.source, order=replay, mcp_calls_this_turn=self.hub.trace[trace_start:],
                )
            return AgentTurnResult(
                reply=(
                    f"Order {replay['order_id']} is already confirmed (idempotent guard). "
                    "Stock was not deducted again."
                ),
                state=self.state,
                nlu_source=parsed.source,
                order=replay,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        if self.state == "AWAITING_CONFIRMATION":
            return await self._handle_confirmation_turn(parsed.intent, parsed.source, trace_start)

        if self.state == "AWAITING_SUBSTITUTE":
            return await self._handle_substitute_turn(user_text, parsed.intent, parsed.source, trace_start)

        if self.state == "AWAITING_CLARIFICATION":
            return await self._handle_clarification_turn(user_text, parsed.intent, parsed.clarification_text, parsed.source, trace_start)

        if parsed.intent == "cancel_order":
            self._clear_session_order()
            self.state = "COLLECTING"
            return AgentTurnResult(
                reply="Theek hai, order cancel kar diya hai. Stock unchanged.",
                state=self.state,
                nlu_source=parsed.source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        if parsed.intent == "greeting" or not parsed.items:
            return AgentTurnResult(
                reply="Namaste! Aapko kya saman chahiye? (e.g., 2 Maggi, 1 doodh, etc.)",
                state=self.state,
                nlu_source=parsed.source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        if self.state == "COMPLETED":
            self.state = "COLLECTING"
            self.last_order = None
            self.last_idempotency_key = None

        for item in parsed.items:
            self.queue.append(self._to_work_item(item))

        return await self._advance_pipeline(parsed.source, trace_start)

    async def _checkout(
        self, items: list[dict[str, Any]], key: str, *, cart_revision: int | None = None
    ) -> dict[str, Any]:
        if isinstance(self.hub, CustomerMCPHub):
            return await self.hub.checkout(items, key, cart_revision=cart_revision)
        return await self.hub.call_tool(
            "billing", "checkout_order",
            {
                "customer_id": self.customer_id,
                "items": items,
                "idempotency_key": key,
                "confirmed": True,
                "scope_token": self.hub.issue_token("billing:checkout"),
            },
        )

    def _build_context_hint(self) -> str:
        if self.pending_clarification is not None:
            names = [c["name"] for c in self.pending_clarification.candidates]
            return f"clarify {self.pending_clarification.clarify_kind} for {self.pending_clarification.product_hint}: {names}"
        if self.pending_substitute is not None:
            return f"substitute {self.pending_substitute['substitute_name']} for {self.pending_substitute['requested_name']}"
        if self.pending_quote is not None:
            return f"confirm quote total Rs {self.pending_quote['total_amount']}"
        return ""

    @staticmethod
    def _to_work_item(item: ParsedItem) -> PendingWorkItem:
        return PendingWorkItem(
            raw_text=item.raw_text,
            product_hint=item.product_hint,
            quantity=item.quantity,
            is_history_ref=item.is_history_ref,
            history_category=item.history_category,
        )

    async def _handle_clarification_turn(
        self,
        user_text: str,
        intent: str,
        clarification_text: str | None,
        nlu_source: str,
        trace_start: int,
    ) -> AgentTurnResult:
        if intent == "cancel_order":
            self._clear_session_order()
            self.state = "COLLECTING"
            return AgentTurnResult(
                reply="Order cancel kar diya gaya hai.",
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        pending = self.pending_clarification
        if pending is None:
            raise RuntimeError("Clarification state without pending item")
        answer = (clarification_text or user_text).strip().lower()

        if pending.clarify_kind == "quantity":
            digits = [int(tok) for tok in answer.replace("packet", " ").split() if tok.isdigit()]
            qty_map = {"ek": 1, "one": 1, "do": 2, "two": 2, "teen": 3, "chaar": 4, "paanch": 5}
            qty = digits[0] if digits else next((v for k, v in qty_map.items() if k in answer.split()), None)
            if qty is None or qty <= 0:
                return AgentTurnResult(
                    reply=f"Please number mein batayein — {pending.product_hint} ke kitne packet chahiye?",
                    state=self.state,
                    nlu_source=nlu_source,
                    mcp_calls_this_turn=self.hub.trace[trace_start:],
                )
            pending.quantity = qty
            self.pending_clarification = None
            self.queue.insert(0, pending)
            self.state = "COLLECTING"
            return await self._advance_pipeline(nlu_source, trace_start)

        # Product variant clarification
        chosen: dict[str, Any] | None = None
        if answer.isdigit() and 1 <= int(answer) <= len(pending.candidates):
            chosen = pending.candidates[int(answer) - 1]
        else:
            search_res = await self.hub.call_tool(
                "inventory",
                "search_products",
                {"query": f"{pending.product_hint} {answer}".strip()},
            )
            candidate_skus = {c["sku"] for c in pending.candidates}
            narrowed = [m for m in search_res.get("matches", []) if m["sku"] in candidate_skus]
            if narrowed and (len(narrowed) == 1 or narrowed[0]["match_score"] > narrowed[1]["match_score"]):
                chosen = narrowed[0]
            else:
                for cand in pending.candidates:
                    if answer in cand["name"].lower() or answer in cand["sku"].lower():
                        chosen = cand
                        break

        if chosen is None:
            opts = " ya ".join(f"{c['name']} (Rs {c['unit_price']:.0f})" for c in pending.candidates)
            return AgentTurnResult(
                reply=f"Samajh nahi aaya — inmein se kaunsa chahiye: {opts}?",
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        self.pending_clarification = None
        self.state = "COLLECTING"
        qty = pending.quantity or 1
        if int(chosen["stock_qty"]) < qty:
            return await self._offer_substitute(chosen, qty, nlu_source, trace_start)

        self._add_to_cart(chosen, qty)
        return await self._advance_pipeline(nlu_source, trace_start)

    async def _handle_substitute_turn(
        self,
        user_text: str,
        intent: str,
        nlu_source: str,
        trace_start: int,
    ) -> AgentTurnResult:
        sub = self.pending_substitute
        if sub is None:
            raise RuntimeError("Substitute state without pending substitute")
        lower = user_text.lower()

        if intent == "substitute_accept" or sub["substitute_name"].lower() in lower or "good day" in lower:
            product = {
                "sku": sub["substitute_sku"],
                "name": sub["substitute_name"],
                "unit": sub["substitute_unit"],
                "unit_price": sub["substitute_price"],
            }
            self._add_to_cart(product, sub["quantity"])
            note = f"Theek hai, {sub['substitute_name']} ({sub['quantity']} {sub['substitute_unit']}) add kar diya."
        elif intent == "substitute_decline":
            note = f"Theek hai, {sub['requested_name']} aur substitute dono skip kar diye (stock unchanged)."
        else:
            return AgentTurnResult(
                reply=(
                    f"{sub['requested_name']} sold out hai. Kya main {sub['substitute_name']} "
                    f"(Rs {sub['substitute_price']:.0f}) add karoon? (haan / nahi)"
                ),
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        self.pending_substitute = None
        self.state = "COLLECTING"
        return await self._advance_pipeline(nlu_source, trace_start, prefix_note=note)

    async def _handle_confirmation_turn(
        self,
        intent: str,
        nlu_source: str,
        trace_start: int,
    ) -> AgentTurnResult:
        if intent == "cancel_order":
            self._clear_session_order()
            self.state = "COLLECTING"
            return AgentTurnResult(
                reply="Order cancel kar diya gaya hai. Koi stock deduct nahi hua.",
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        if intent != "confirm_order":
            total = self.pending_quote["total_amount"] if self.pending_quote else 0.0
            return AgentTurnResult(
                reply=f"Total bill Rs {total:.2f} hai. Order confirm karne ke liye 'haan confirm kar do' ya 'nahi' bolein.",
                state=self.state,
                nlu_source=nlu_source,
                quote=self.pending_quote,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        if self.pending_idempotency_key is None:
            raise RuntimeError("Confirmation state without idempotency key")
        checkout_items = [
            {"sku": item["sku"], "quantity": item["quantity"]}
            for item in self.cart.values()
        ]
        order = await self._checkout(
            checkout_items, self.pending_idempotency_key, cart_revision=self.checkout_cart_revision,
        )
        if not order.get("ok"):
            if order.get("error") != "TOOL_FAILED" or not isinstance(self.hub, CustomerMCPHub):
                self.state = "COLLECTING"
                self.pending_quote = None
                self.pending_idempotency_key = None
            return AgentTurnResult(
                reply=f"Checkout nahi ho saka ({order.get('error')}): {order.get('message', '')}",
                state=self.state,
                nlu_source=nlu_source,
                order=order,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        scoped = isinstance(self.hub, CustomerMCPHub)
        low_stock_alerts: list[dict[str, Any]] = [] if scoped else list(order.get("low_stock_items", []))
        supplier_drafts: list[dict[str, Any]] = []
        if low_stock_alerts and not isinstance(self.hub, CustomerMCPHub):
            await self.hub.call_tool("inventory", "check_low_stock", {})
            for low_item in low_stock_alerts:
                draft = await self.hub.call_tool(
                    "supplier_comms",
                    "generate_restock_draft",
                    {
                        "sku": low_item["sku"],
                        "scope_token": self.hub.issue_token("supplier:draft"),
                    },
                )
                if draft.get("ok"):
                    supplier_drafts.append(draft)

        self.last_order = order
        self.last_idempotency_key = self.pending_idempotency_key
        self._clear_session_order()
        self.state = "COMPLETED"

        lines = [
            f"- {item['product_name']} x{item['quantity']} = Rs {item['line_total']:.2f}"
            + (f" (bacha stock: {item['remaining_stock']})" if not scoped and "remaining_stock" in item else "")
            for item in order.get("items", [])
        ]
        reply_parts = [
            f"Order confirmed! Receipt #{order['order_id']} | Total: Rs {order['total_amount']:.2f}",
            *lines,
        ]
        if low_stock_alerts:
            alert_names = ", ".join(f"{x['product_name']} ({x['remaining_stock']} left)" for x in low_stock_alerts)
            reply_parts.append(f"LOW STOCK ALERT: {alert_names}")
        if supplier_drafts:
            draft_notes = ", ".join(f"{d['draft_id']} -> {d['supplier_name']} (+{d['suggested_qty']})" for d in supplier_drafts)
            reply_parts.append(f"Supplier restock draft ready: {draft_notes}")

        return AgentTurnResult(
            reply="\n".join(reply_parts),
            state=self.state,
            nlu_source=nlu_source,
            order=order,
            low_stock_alerts=low_stock_alerts,
            supplier_drafts=supplier_drafts,
            mcp_calls_this_turn=self.hub.trace[trace_start:],
        )

    async def _offer_substitute(
        self,
        product: dict[str, Any],
        qty: int,
        nlu_source: str,
        trace_start: int,
    ) -> AgentTurnResult:
        subs_res = await self.hub.call_tool("inventory", "suggest_substitutes", {"sku": product["sku"]})
        subs = [s for s in subs_res.get("substitutes", []) if int(s["stock_qty"]) >= qty]
        if not subs:
            return AgentTurnResult(
                reply=f"Maaf kijiye, {product['name']} sold out hai aur koi in-stock substitute available nahi hai.",
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )
        best = subs[0]
        self.pending_substitute = {
            "requested_sku": product["sku"],
            "requested_name": product["name"],
            "substitute_sku": best["sku"],
            "substitute_name": best["name"],
            "substitute_unit": best["unit"],
            "substitute_price": float(best["unit_price"]),
            "substitute_stock": int(best["stock_qty"]),
            "quantity": qty,
            "alternatives": subs,
        }
        self.state = "AWAITING_SUBSTITUTE"
        stock_suffix = "" if isinstance(self.hub, CustomerMCPHub) else f", {best['stock_qty']} in stock"
        sold_out_suffix = "" if isinstance(self.hub, CustomerMCPHub) else f" (stock: {product['stock_qty']})"
        return AgentTurnResult(
            reply=(
                f"{product['name']} abhi sold out hai{sold_out_suffix}. "
                f"Kya iski jagah {best['name']} (Rs {best['unit_price']:.0f}{stock_suffix}) de doon? (haan / nahi)"
            ),
            state=self.state,
            nlu_source=nlu_source,
            mcp_calls_this_turn=self.hub.trace[trace_start:],
        )

    async def _advance_pipeline(
        self,
        nlu_source: str,
        trace_start: int,
        prefix_note: str = "",
    ) -> AgentTurnResult:
        while self.queue:
            item = self.queue.pop(0)

            if item.is_history_ref:
                lookup = {"category_or_hint": item.history_category or item.product_hint or "biscuit"}
                if not isinstance(self.hub, CustomerMCPHub):
                    lookup["customer_id"] = self.customer_id
                hist = await self.hub.call_tool(
                    "customer_history", "get_last_ordered_by_category", lookup,
                )
                if not hist.get("found"):
                    self.pending_clarification = PendingWorkItem(
                        raw_text=item.raw_text,
                        product_hint=item.history_category or item.product_hint,
                        quantity=item.quantity or 1,
                        clarify_kind="product",
                    )
                    self.state = "AWAITING_CLARIFICATION"
                    return AgentTurnResult(
                        reply="Pichle order mein woh item nahi mila — kaunsa product chahiye?",
                        state=self.state,
                        nlu_source=nlu_source,
                        mcp_calls_this_turn=self.hub.trace[trace_start:],
                    )
                qty = item.quantity or int(hist.get("last_quantity", 1))
                prod_res = await self.hub.call_tool("inventory", "get_product", {"sku": hist["sku"]})
                product = prod_res["product"]
                if int(product["stock_qty"]) < qty:
                    return await self._offer_substitute(product, qty, nlu_source, trace_start)
                self._add_to_cart(product, qty)
                continue

            if item.quantity is None:
                item.clarify_kind = "quantity"
                self.pending_clarification = item
                self.state = "AWAITING_CLARIFICATION"
                return AgentTurnResult(
                    reply=f"{item.product_hint.title()} ke kitne packet/unit chahiye?",
                    state=self.state,
                    nlu_source=nlu_source,
                    mcp_calls_this_turn=self.hub.trace[trace_start:],
                )

            search_res = await self.hub.call_tool(
                "inventory",
                "search_products",
                {"query": item.product_hint},
            )
            matches = search_res.get("matches", [])
            if not matches:
                return AgentTurnResult(
                    reply=f"Maaf kijiye, '{item.product_hint}' store inventory mein nahi mila.",
                    state=self.state,
                    nlu_source=nlu_source,
                    mcp_calls_this_turn=self.hub.trace[trace_start:],
                )

            top_score = matches[0]["match_score"]
            top_ties = [m for m in matches if m["match_score"] == top_score]
            if len(top_ties) > 1:
                item.candidates = top_ties
                item.clarify_kind = "product"
                self.pending_clarification = item
                self.state = "AWAITING_CLARIFICATION"
                options = " ya ".join(
                    f"{m['name']} (Rs {m['unit_price']:.0f})" for m in top_ties
                )
                return AgentTurnResult(
                    reply=f"{item.product_hint.title()} mein kaunsa chahiye: {options}?",
                    state=self.state,
                    nlu_source=nlu_source,
                    mcp_calls_this_turn=self.hub.trace[trace_start:],
                )

            chosen = matches[0]
            if int(chosen["stock_qty"]) < item.quantity:
                return await self._offer_substitute(chosen, item.quantity, nlu_source, trace_start)
            self._add_to_cart(chosen, item.quantity)

        if not self.cart:
            self.state = "COLLECTING"
            msg = prefix_note or "Cart khaali hai — koi order place nahi hua."
            return AgentTurnResult(
                reply=msg,
                state=self.state,
                nlu_source=nlu_source,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        quote_items = [{"sku": c["sku"], "quantity": c["quantity"]} for c in self.cart.values()]
        quote = await self.hub.call_tool("billing", "create_quote", {"items": quote_items})
        if not quote.get("ok"):
            self.state = "COLLECTING"
            return AgentTurnResult(
                reply=("Could not quote this bag. Check item availability and try again."
                       if isinstance(self.hub, CustomerMCPHub) else f"Quote create nahi ho saka: {quote}"),
                state=self.state,
                nlu_source=nlu_source,
                quote=quote,
                mcp_calls_this_turn=self.hub.trace[trace_start:],
            )

        self.pending_quote = quote
        self.pending_idempotency_key = self.checkout_cycle_key or f"order-{uuid.uuid4().hex[:12]}"
        self.state = "AWAITING_CONFIRMATION"

        bill_lines = [
            f"- {line['product_name']} x{line['quantity']} @ Rs {line['unit_price']:.2f} = Rs {line['line_total']:.2f}"
            for line in quote["lines"]
        ]
        header = f"{prefix_note}\n" if prefix_note else ""
        reply = (
            f"{header}Aapka Quote (stored prices se):\n"
            + "\n".join(bill_lines)
            + f"\nTotal: Rs {quote['total_amount']:.2f}\nOrder confirm karoon? (haan / nahi)"
        )
        return AgentTurnResult(
            reply=reply,
            state=self.state,
            nlu_source=nlu_source,
            quote=quote,
            mcp_calls_this_turn=self.hub.trace[trace_start:],
        )
