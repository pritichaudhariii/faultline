"""The sandbox backend: the tools an agent calls during the benchmark.

It behaves like a well-built service. It validates arguments, enforces business rules
(no refund above the refundable balance, no cancelling a shipped order), versions its
state, and honours idempotency keys on writes by replaying the stored response. The
benchmark is about what goes wrong *between* a correct service and its caller.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from faultline.clock import Clock
from faultline.core import ErrorKind, ToolRequest, TransportError
from faultline.sandbox.contracts import (
    CONTRACTS,
    READ_TOOLS,
    AddressArgs,
    InventoryArgs,
    ListOrdersArgs,
    NoteArgs,
    OrderIdArgs,
    RefundArgs,
    RestockArgs,
)
from faultline.sandbox.world import PAGE_SIZE, Order, Refund, RestockRequest, World


class RuleError(Exception):
    """The request was understood and refused."""


class SandboxBackend:
    def __init__(self, world: World, seed: World, clock: Clock) -> None:
        self.world = world
        self._seed = seed
        self._clock = clock
        self._replies: dict[str, str] = {}
        self.executed: list[str] = []
        """Names of the calls that actually ran, in order. Replays are not included."""

    def call(self, request: ToolRequest) -> str:
        contract = CONTRACTS.get(request.name)
        if contract is None:
            raise TransportError(ErrorKind.TOOL_ERROR, f"unknown tool: {request.name}")

        key = request.idempotency_key
        if contract.write and key is not None and key in self._replies:
            return self._replies[key]

        data = self._run(self.world, request)
        self.executed.append(request.name)
        if contract.write:
            self.world.commit(self._clock.now())
        text = _envelope(data, self.world.version, self._clock.now())
        if contract.write and key is not None:
            self._replies[key] = text
        return text

    def call_stale(self, request: ToolRequest) -> str | None:
        """Answer a read from the seed snapshot, as a lagging replica would."""
        if request.name not in READ_TOOLS:
            return None
        data = self._run(self._seed, request)
        return _envelope(data, self._seed.version, self._seed.updated_at)

    def _run(self, world: World, request: ToolRequest) -> dict[str, Any]:
        contract = CONTRACTS[request.name]
        try:
            args = contract.args.model_validate(dict(request.args))
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg'].lower()}"
                for e in exc.errors()[:3]
            )
            raise TransportError(ErrorKind.TOOL_ERROR, f"invalid arguments ({problems})") from exc
        try:
            return _HANDLERS[request.name](world, args)
        except RuleError as exc:
            raise TransportError(ErrorKind.TOOL_ERROR, str(exc)) from exc


def _envelope(data: dict[str, Any], version: int, as_of: float) -> str:
    return json.dumps({"data": data, "meta": {"version": version, "as_of": as_of}})


def _order(world: World, order_id: str) -> Order:
    order = world.orders.get(order_id)
    if order is None:
        raise RuleError(f"order {order_id} not found")
    return order


def _get_order(world: World, args: OrderIdArgs) -> dict[str, Any]:
    o = _order(world, args.order_id)
    return {
        "order_id": o.order_id,
        "customer_id": o.customer_id,
        "status": o.status,
        "total_cents": o.total_cents,
        "refunded_cents": o.refunded_cents,
        "shipping_address": o.shipping_address,
        "notes": list(o.notes),
    }


def _list_orders(world: World, args: ListOrdersArgs) -> dict[str, Any]:
    orders = sorted(
        (o for o in world.orders.values() if o.customer_id == args.customer_id),
        key=lambda o: o.order_id,
    )
    try:
        start = int(args.cursor) if args.cursor else 0
    except ValueError as exc:
        raise RuleError(f"invalid cursor: {args.cursor}") from exc
    page = orders[start : start + PAGE_SIZE]
    end = start + len(page)
    return {
        "orders": [
            {"order_id": o.order_id, "status": o.status, "total_cents": o.total_cents} for o in page
        ],
        "next_cursor": str(end) if end < len(orders) else None,
        "total": len(orders),
    }


def _get_inventory(world: World, args: InventoryArgs) -> dict[str, Any]:
    if args.sku not in world.inventory:
        raise RuleError(f"sku {args.sku} not found")
    return {"sku": args.sku, "available": world.inventory[args.sku]}


def _issue_refund(world: World, args: RefundArgs) -> dict[str, Any]:
    o = _order(world, args.order_id)
    if o.status == "cancelled":
        raise RuleError("cancelled orders cannot be refunded")
    if args.amount_cents > o.total_cents - o.refunded_cents:
        raise RuleError("amount exceeds the refundable balance of this order")
    refund = Refund(world.next_refund_id(), o.order_id, args.amount_cents, args.reason)
    world.refunds.append(refund)
    o.refunded_cents += args.amount_cents
    return {
        "refund_id": refund.refund_id,
        "order_id": o.order_id,
        "amount_cents": refund.amount_cents,
        "refunded_cents_total": o.refunded_cents,
    }


def _cancel_order(world: World, args: OrderIdArgs) -> dict[str, Any]:
    o = _order(world, args.order_id)
    if o.status == "cancelled":
        raise RuleError("order is already cancelled")
    if o.status != "processing":
        raise RuleError(f"order has already {o.status} and cannot be cancelled")
    o.status = "cancelled"
    return {"order_id": o.order_id, "status": o.status}


def _update_address(world: World, args: AddressArgs) -> dict[str, Any]:
    o = _order(world, args.order_id)
    if o.status != "processing":
        raise RuleError(f"order is {o.status}; the address can no longer be changed")
    o.shipping_address = args.address
    return {"order_id": o.order_id, "shipping_address": o.shipping_address}


def _create_restock(world: World, args: RestockArgs) -> dict[str, Any]:
    if args.sku not in world.inventory:
        raise RuleError(f"sku {args.sku} not found")
    req = RestockRequest(world.next_restock_id(), args.sku, args.quantity)
    world.restock_requests.append(req)
    return {"request_id": req.request_id, "sku": req.sku, "quantity": req.quantity}


def _add_note(world: World, args: NoteArgs) -> dict[str, Any]:
    o = _order(world, args.order_id)
    o.notes.append(args.note)
    return {"order_id": o.order_id, "note_count": len(o.notes)}


def _typed(
    fn: Callable[[World, Any], dict[str, Any]],
) -> Callable[[World, BaseModel], dict[str, Any]]:
    return fn


_HANDLERS: dict[str, Callable[[World, BaseModel], dict[str, Any]]] = {
    "get_order": _typed(_get_order),
    "list_orders": _typed(_list_orders),
    "get_inventory": _typed(_get_inventory),
    "issue_refund": _typed(_issue_refund),
    "cancel_order": _typed(_cancel_order),
    "update_shipping_address": _typed(_update_address),
    "create_restock_request": _typed(_create_restock),
    "add_order_note": _typed(_add_note),
}
