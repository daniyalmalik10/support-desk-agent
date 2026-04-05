"""The agent's tools for orders, returns, refunds and tickets.

Security rules live here, not in the prompt:

- The customer comes from the session (``ToolRuntime.context``), never from a tool argument, so the
  model cannot be talked into reading or refunding someone else's order.
- Amounts come from the database. ``request_refund`` takes no amount argument at all.
- Refunds above the approval threshold pause the graph (``interrupt``) until a person decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import interrupt

from supportdesk.config import Settings
from supportdesk.store import Item, Order, Store, StoreError, euros


@dataclass
class AgentContext:
    """Trusted, per-request facts. Set by the API from the session, never by the model."""

    customer_id: str
    thread_id: str
    store: Store
    settings: Settings


Runtime = ToolRuntime[AgentContext, Any]


def _describe(order: Order) -> str:
    lines = [f"Order {order.id} (placed {order.placed_on.isoformat()}), status: {order.status}"]
    if order.shipped_on:
        lines.append(f"Shipped {order.shipped_on.isoformat()} with {order.carrier}, tracking {order.tracking_number}")
    if order.delivered_on:
        lines.append(f"Delivered {order.delivered_on.isoformat()}")
    for item in order.items:
        flag = "" if item.returnable else " (not returnable)"
        lines.append(f"- {item.sku}: {item.quantity} x {item.name}, {euros(item.total_cents)}{flag}")
    lines.append(f"Order total: {euros(order.total_cents)}")
    return "\n".join(lines)


def _pick_item(order: Order, sku: str | None) -> Item:
    if sku:
        for item in order.items:
            if item.sku.lower() == sku.strip().lower():
                return item
        raise StoreError(f"Order {order.id} has no item {sku}. Items: {', '.join(i.sku for i in order.items)}.")
    if len(order.items) > 1:
        raise StoreError(
            f"Order {order.id} has several items ({', '.join(i.sku for i in order.items)}); ask which one."
        )
    return order.items[0]


def _key(runtime: Runtime, kind: str) -> str:
    return f"{runtime.context.thread_id}:{kind}:{runtime.tool_call_id}"


@tool
def list_my_orders(runtime: Runtime) -> str:
    """List the customer's orders, newest first, with status and items."""
    ctx = runtime.context
    orders = ctx.store.orders_for(ctx.customer_id)
    if not orders:
        return "This customer has no orders."
    return "\n\n".join(_describe(o) for o in orders)


@tool
def get_order(order_id: str, runtime: Runtime) -> str:
    """Get one order's status, shipping and tracking details, delivery date and items."""
    ctx = runtime.context
    try:
        return _describe(ctx.store.order_for(ctx.customer_id, order_id))
    except StoreError as exc:
        return str(exc)


@tool
def check_return_eligibility(order_id: str, runtime: Runtime, sku: str | None = None) -> str:
    """Check whether an item of an order can be returned and refunded, and for how much.

    Pass ``sku`` when the order has more than one item.
    """
    ctx = runtime.context
    try:
        order = ctx.store.order_for(ctx.customer_id, order_id)
        item = _pick_item(order, sku)
    except StoreError as exc:
        return str(exc)
    result = ctx.store.return_eligibility(order, item, window_days=ctx.settings.return_window_days)
    if not result.eligible:
        return f"eligible: no\nreason: {result.reason}"
    review = (
        "yes, a person reviews refunds of this size"
        if result.refundable_cents > ctx.settings.refund_approval_threshold_eur * 100
        else "no, it is approved automatically"
    )
    return (
        f"eligible: yes\nitem: {item.sku} ({item.name})\nrefund amount: {euros(result.refundable_cents)}\n"
        f"needs review: {review}\nreason: {result.reason}"
    )


@tool
def request_refund(order_id: str, reason: str, runtime: Runtime, sku: str | None = None) -> str:
    """Refund a returned item to the original payment method.

    Only call this after the customer has asked for a refund. The amount is taken from the order;
    refunds above the review threshold wait for a person to approve them.
    """
    ctx = runtime.context
    settings, store = ctx.settings, ctx.store
    key = _key(runtime, "refund")
    try:
        order = store.order_for(ctx.customer_id, order_id)
        item = _pick_item(order, sku)
    except StoreError as exc:
        return str(exc)

    # On resume after an approval the tool runs again from the top; the refund then already exists.
    refund = store.refund_by_key(key)
    if refund is None:
        check = store.return_eligibility(order, item, window_days=settings.return_window_days)
        if not check.eligible:
            return f"Refund not possible. reason: {check.reason}"
        if check.refundable_cents > settings.refund_hard_limit_eur * 100:
            return (
                f"Refunds above {euros(int(settings.refund_hard_limit_eur * 100))} cannot be handled in chat. "
                "Create a ticket for the support team instead."
            )
        needs_review = check.refundable_cents > settings.refund_approval_threshold_eur * 100
        refund = store.create_refund(
            order=order,
            item=item,
            reason=reason[:500],
            status="pending_approval" if needs_review else "approved",
            thread_id=ctx.thread_id,
            request_key=key,
        )

    if refund.status == "pending_approval":
        decision = interrupt(
            {
                "type": "refund_approval",
                "refund_id": refund.id,
                "order_id": order.id,
                "item": f"{item.sku} ({item.name})",
                "amount": euros(refund.amount_cents),
                "reason": refund.reason,
                "customer_id": ctx.customer_id,
            }
        )
        refund = store.decide_refund(
            refund.id,
            approved=bool(decision.get("approved")),
            reviewer=str(decision.get("reviewer") or "support"),
            note=str(decision.get("note") or ""),
        )

    if refund.status == "approved":
        how = "reviewed and approved by the support team" if refund.reviewer else "approved automatically"
        return (
            f"Refund #{refund.id} for {item.name}\nstatus: approved ({how})\namount: {euros(refund.amount_cents)}\n"
            "paid to: the original payment method, within 5 to 7 business days"
        )
    note = f"\nreviewer note: {refund.review_note}" if refund.review_note else ""
    return f"Refund #{refund.id} for {item.name}\nstatus: rejected by the support team{note}"


@tool
def create_ticket(
    subject: str,
    summary: str,
    runtime: Runtime,
    priority: Literal["low", "normal", "high"] = "normal",
    order_id: str | None = None,
) -> str:
    """Hand the case to the human support team, for anything the other tools cannot solve.

    Examples: lost parcels, defects and warranty claims, cancellations, complaints, or when the
    customer asks for a person. Summarise the problem; do not include payment data.
    """
    ctx = runtime.context
    if order_id:
        try:
            order_id = ctx.store.order_for(ctx.customer_id, order_id).id
        except StoreError as exc:
            return str(exc)
    ticket_id = ctx.store.create_ticket(
        customer_id=ctx.customer_id,
        order_id=order_id,
        subject=subject,
        summary=summary,
        priority=priority,
        request_key=_key(runtime, "ticket"),
    )
    return (
        f"Ticket #{ticket_id} created with {priority} priority. "
        "The support team replies by email within one business day."
    )


SHOP_TOOLS: list[BaseTool] = [list_my_orders, get_order, check_return_eligibility, request_refund, create_ticket]
