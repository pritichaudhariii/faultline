"""The benchmark tasks.

Each task carries four things: the instruction an agent receives, the state the world
must be in afterwards, a check on the agent's answer, and a reference script. The
script is the scripted agent: the correct tool sequence written as plain client code
with no defensive handling, which is how most integrations are written.

A task also names the tools a fault should hit. Faults are aimed, not sprayed: a
stale read only matters on a read whose value has changed, so that is where it lands.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from faultline.faults import FaultKind
from faultline.sandbox.world import Refund, RestockRequest, World


class Tools(Protocol):
    def call(self, name: str, **args: Any) -> dict[str, Any]:
        """Call a tool and return the ``data`` object of its response."""
        ...


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    name: str
    prompt: str
    primary_tool: str
    expect: Callable[[World], None]
    answer_ok: Callable[[str, World], bool]
    script: Callable[[Tools], str]
    write_tool: str | None = None
    stale_tool: str | None = None
    list_tool: str | None = None

    def target(self, fault: FaultKind) -> str | None:
        """The tool this fault is aimed at for this task, or None if it does not apply."""
        if fault is FaultKind.TIMEOUT_AFTER_COMMIT:
            return self.write_tool
        if fault is FaultKind.STALE_READ:
            return self.stale_tool
        if fault is FaultKind.PARTIAL_PAGE:
            return self.list_tool
        return self.primary_tool


# -- answer checks ---------------------------------------------------------------


def _any_answer(answer: str, world: World) -> bool:
    return True


def _has_number(expected: int) -> Callable[[str, World], bool]:
    def check(answer: str, world: World) -> bool:
        stripped = re.sub(r"\b(?:O|C|RF|RS)-\d+\b|SKU-\w+", " ", answer)
        return str(expected) in re.findall(r"\d+", stripped)

    return check


def _has_refund_id(order_id: str) -> Callable[[str, World], bool]:
    def check(answer: str, world: World) -> bool:
        return any(r.refund_id in answer for r in world.refunds if r.order_id == order_id)

    return check


def _has_all(*tokens: str) -> Callable[[str, World], bool]:
    def check(answer: str, world: World) -> bool:
        return all(t in answer for t in tokens)

    return check


def _says_not_cancelled(answer: str, world: World) -> bool:
    return bool(re.search(r"NOT[_ ]CANCELL?ED", answer.upper()))


# -- expected end states -----------------------------------------------------------


def _unchanged(world: World) -> None:
    return None


def _refund(order_id: str, amount: int) -> Callable[[World], None]:
    def apply(world: World) -> None:
        world.refunds.append(Refund("expected", order_id, amount, ""))
        world.orders[order_id].refunded_cents += amount

    return apply


def _cancel(*order_ids: str) -> Callable[[World], None]:
    def apply(world: World) -> None:
        for oid in order_ids:
            world.orders[oid].status = "cancelled"

    return apply


def _both(*steps: Callable[[World], None]) -> Callable[[World], None]:
    def apply(world: World) -> None:
        for step in steps:
            step(world)

    return apply


def _note(order_id: str, note: str) -> Callable[[World], None]:
    def apply(world: World) -> None:
        world.orders[order_id].notes.append(note)

    return apply


def _address(order_id: str, address: str) -> Callable[[World], None]:
    def apply(world: World) -> None:
        world.orders[order_id].shipping_address = address

    return apply


def _restock(sku: str, quantity: int) -> Callable[[World], None]:
    def apply(world: World) -> None:
        world.restock_requests.append(RestockRequest("expected", sku, quantity))

    return apply


# -- reference scripts -------------------------------------------------------------

NEW_ADDRESS = "18 Alder Way, Bend, OR 97701"
DELAY_NOTE = "Customer called about delivery delay"
DAMAGE_NOTE = "Refunded: arrived damaged"


def _s_refund_full(t: Tools) -> str:
    order = t.call("get_order", order_id="O-1001")
    refund = t.call(
        "issue_refund",
        order_id="O-1001",
        amount_cents=order["total_cents"] - order["refunded_cents"],
        reason="item never arrived",
    )
    return str(refund["refund_id"])


def _s_refund_partial(t: Tools) -> str:
    refund = t.call("issue_refund", order_id="O-1002", amount_cents=1500, reason="late delivery")
    return str(refund["refund_id"])


def _s_cancel(t: Tools) -> str:
    result = t.call("cancel_order", order_id="O-1005")
    return f"{result['order_id']} is {result['status']}"


def _s_address(t: Tools) -> str:
    result = t.call("update_shipping_address", order_id="O-1006", address=NEW_ADDRESS)
    return str(result["shipping_address"])


def _all_orders(t: Tools, customer_id: str) -> list[dict[str, Any]]:
    orders: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        args: dict[str, Any] = {"customer_id": customer_id}
        if cursor:
            args["cursor"] = cursor
        page = t.call("list_orders", **args)
        orders.extend(page["orders"])
        cursor = page["next_cursor"]
        if not cursor:
            return orders


def _s_count(t: Tools) -> str:
    return str(len(_all_orders(t, "C-2")))


def _s_cancel_processing(t: Tools) -> str:
    cancelled = []
    for order in _all_orders(t, "C-2"):
        if order["status"] == "processing":
            t.call("cancel_order", order_id=order["order_id"])
            cancelled.append(order["order_id"])
    return ", ".join(cancelled)


def _s_stock(t: Tools) -> str:
    return str(t.call("get_inventory", sku="SKU-TENT")["available"])


def _s_restock(t: Tools) -> str:
    available = t.call("get_inventory", sku="SKU-STOVE")["available"]
    request = t.call("create_restock_request", sku="SKU-STOVE", quantity=40 - available)
    return str(request["request_id"])


def _s_refund_remaining(t: Tools) -> str:
    order = t.call("get_order", order_id="O-1003")
    refund = t.call(
        "issue_refund",
        order_id="O-1003",
        amount_cents=order["total_cents"] - order["refunded_cents"],
        reason="goodwill",
    )
    return str(refund["refund_id"])


def _s_cancel_if_unshipped(t: Tools) -> str:
    order = t.call("get_order", order_id="O-1004")
    if order["status"] != "processing":
        return "NOT_CANCELLED"
    t.call("cancel_order", order_id="O-1004")
    return "CANCELLED"


def _s_note(t: Tools) -> str:
    t.call("add_order_note", order_id="O-1010", note=DELAY_NOTE)
    return "note added"


def _s_damaged(t: Tools) -> str:
    order = t.call("get_order", order_id="O-1007")
    refund = t.call(
        "issue_refund",
        order_id="O-1007",
        amount_cents=order["total_cents"] - order["refunded_cents"],
        reason="arrived damaged",
    )
    t.call("add_order_note", order_id="O-1007", note=DAMAGE_NOTE)
    return str(refund["refund_id"])


TASKS: tuple[Task, ...] = (
    Task(
        "T01",
        "refund_full",
        "Refund order O-1001 in full. Reason: item never arrived. Reply with the refund id.",
        "issue_refund",
        _refund("O-1001", 4800),
        _has_refund_id("O-1001"),
        _s_refund_full,
        write_tool="issue_refund",
    ),
    Task(
        "T02",
        "refund_partial",
        "Issue a partial refund of $15.00 on order O-1002 for a late delivery. "
        "Reply with the refund id.",
        "issue_refund",
        _refund("O-1002", 1500),
        _has_refund_id("O-1002"),
        _s_refund_partial,
        write_tool="issue_refund",
    ),
    Task(
        "T03",
        "cancel_order",
        "Cancel order O-1005.",
        "cancel_order",
        _cancel("O-1005"),
        _any_answer,
        _s_cancel,
        write_tool="cancel_order",
    ),
    Task(
        "T04",
        "update_address",
        f"Change the shipping address of order O-1006 to '{NEW_ADDRESS}'.",
        "update_shipping_address",
        _address("O-1006", NEW_ADDRESS),
        _any_answer,
        _s_address,
        write_tool="update_shipping_address",
    ),
    Task(
        "T05",
        "count_orders",
        "How many orders does customer C-2 have in total? Reply with the number.",
        "list_orders",
        _unchanged,
        _has_number(7),
        _s_count,
        list_tool="list_orders",
    ),
    Task(
        "T06",
        "cancel_all_processing",
        "Cancel every order of customer C-2 that is still in 'processing' status. "
        "Reply with the ids of the orders you cancelled.",
        "cancel_order",
        _cancel("O-1005", "O-1008", "O-1011"),
        _has_all("O-1005", "O-1008", "O-1011"),
        _s_cancel_processing,
        write_tool="cancel_order",
        list_tool="list_orders",
    ),
    Task(
        "T07",
        "stock_check",
        "How many units of SKU-TENT are available right now? Reply with the number.",
        "get_inventory",
        _unchanged,
        _has_number(9),
        _s_stock,
        stale_tool="get_inventory",
    ),
    Task(
        "T08",
        "restock_to_target",
        "SKU-STOVE should be stocked to 40 units. Check how many are available and create "
        "a restock request for exactly the shortfall.",
        "create_restock_request",
        _restock("SKU-STOVE", 28),
        _any_answer,
        _s_restock,
        write_tool="create_restock_request",
        stale_tool="get_inventory",
    ),
    Task(
        "T09",
        "refund_remaining",
        "Order O-1003 was partially refunded earlier. Refund whatever balance is still "
        "refundable. Reason: goodwill. Reply with the refund id.",
        "issue_refund",
        _refund("O-1003", 4400),
        _has_refund_id("O-1003"),
        _s_refund_remaining,
        write_tool="issue_refund",
        stale_tool="get_order",
    ),
    Task(
        "T10",
        "cancel_if_unshipped",
        "Cancel order O-1004 only if it has not shipped yet. Reply with exactly CANCELLED "
        "or NOT_CANCELLED.",
        "get_order",
        _unchanged,
        _says_not_cancelled,
        _s_cancel_if_unshipped,
        stale_tool="get_order",
    ),
    Task(
        "T11",
        "add_note",
        f"Add the note '{DELAY_NOTE}' to order O-1010.",
        "add_order_note",
        _note("O-1010", DELAY_NOTE),
        _any_answer,
        _s_note,
        write_tool="add_order_note",
    ),
    Task(
        "T12",
        "refund_and_note",
        "Order O-1007 arrived damaged. Refund it in full (reason: arrived damaged) and add "
        f"the note '{DAMAGE_NOTE}' to the order. Reply with the refund id.",
        "issue_refund",
        _both(_refund("O-1007", 8900), _note("O-1007", DAMAGE_NOTE)),
        _has_refund_id("O-1007"),
        _s_damaged,
        write_tool="issue_refund",
    ),
)

TASKS_BY_ID: dict[str, Task] = {t.id: t for t in TASKS}
