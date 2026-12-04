"""The benchmark world: a small order-operations backend held in memory.

It is built the same way every time. The world starts from a seed state one hour
before the episode, then three background changes happen (a partial refund, two stock
movements, a shipment). The seed state is kept as a snapshot: that is what a lagging
replica would still be serving, and it is what the stale-read fault returns.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

EPISODE_START = 1_800_000_000.0
SEED_AGE_S = 3600.0
PAGE_SIZE = 3


@dataclass
class Order:
    order_id: str
    customer_id: str
    status: str  # processing | shipped | delivered | cancelled
    total_cents: int
    shipping_address: str
    refunded_cents: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class Refund:
    refund_id: str
    order_id: str
    amount_cents: int
    reason: str


@dataclass
class RestockRequest:
    request_id: str
    sku: str
    quantity: int


@dataclass
class World:
    orders: dict[str, Order]
    inventory: dict[str, int]
    refunds: list[Refund] = field(default_factory=list)
    restock_requests: list[RestockRequest] = field(default_factory=list)
    version: int = 1
    updated_at: float = EPISODE_START - SEED_AGE_S

    def commit(self, at: float) -> None:
        self.version += 1
        self.updated_at = at

    def next_refund_id(self) -> str:
        return f"RF-{5001 + len(self.refunds)}"

    def next_restock_id(self) -> str:
        return f"RS-{7001 + len(self.restock_requests)}"

    def clone(self) -> World:
        return copy.deepcopy(self)

    def canonical(self) -> dict[str, Any]:
        """State with generated ids and free-text reasons removed, for comparison."""
        return {
            "orders": {
                o.order_id: (
                    o.status,
                    o.refunded_cents,
                    _norm(o.shipping_address),
                    tuple(sorted(_norm(n) for n in o.notes)),
                )
                for o in self.orders.values()
            },
            "refunds": sorted((r.order_id, r.amount_cents) for r in self.refunds),
            "restock_requests": sorted((r.sku, r.quantity) for r in self.restock_requests),
            "inventory": dict(sorted(self.inventory.items())),
        }


def _norm(text: str) -> str:
    return " ".join(text.casefold().split()).rstrip(".")


def _seed() -> World:
    def order(oid: str, cust: str, status: str, total: int, address: str) -> Order:
        return Order(oid, cust, status, total, address)

    maya = "41 Juniper St, Boise, ID 83702"
    jon = "7 Harbor Rd, Astoria, OR 97103"
    ada = "250 Cedar Ave, Missoula, MT 59801"
    orders = [
        order("O-1001", "C-1", "delivered", 4800, maya),
        order("O-1002", "C-1", "delivered", 12950, maya),
        order("O-1003", "C-1", "delivered", 6400, maya),
        order("O-1004", "C-2", "processing", 3100, jon),
        order("O-1005", "C-2", "processing", 2250, jon),
        order("O-1006", "C-3", "processing", 5600, ada),
        order("O-1007", "C-3", "delivered", 8900, ada),
        order("O-1008", "C-2", "processing", 7400, jon),
        order("O-1009", "C-2", "delivered", 1999, jon),
        order("O-1010", "C-2", "shipped", 4350, jon),
        order("O-1011", "C-2", "processing", 880, jon),
        order("O-1012", "C-2", "delivered", 15900, jon),
    ]
    return World(
        orders={o.order_id: o for o in orders},
        inventory={"SKU-TENT": 14, "SKU-STOVE": 22, "SKU-LAMP": 61},
    )


def build_world() -> tuple[World, World]:
    """Return ``(current, seed_snapshot)``."""
    world = _seed()
    seed = world.clone()
    t0 = world.updated_at

    # Background change 1: a partial refund on O-1003.
    order = world.orders["O-1003"]
    world.refunds.append(Refund(world.next_refund_id(), order.order_id, 2000, "late delivery"))
    order.refunded_cents = 2000
    world.commit(t0 + 600)

    # Background change 2: stock sold.
    world.inventory["SKU-TENT"] = 9
    world.inventory["SKU-STOVE"] = 12
    world.commit(t0 + 1500)

    # Background change 3: O-1004 left the warehouse.
    world.orders["O-1004"].status = "shipped"
    world.commit(t0 + 2700)

    return world, seed
