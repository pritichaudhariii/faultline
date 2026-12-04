from __future__ import annotations

import json
from typing import Any

import pytest

from faultline.clock import VirtualClock
from faultline.core import ErrorKind, ToolRequest, TransportError
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.contracts import CONTRACTS, RESPONSE_MODELS, tool_specs
from faultline.sandbox.world import build_world
from tests.conftest import req


def data(backend: SandboxBackend, name: str, **args: Any) -> dict[str, Any]:
    return json.loads(backend.call(req(name, **args)))["data"]  # type: ignore[no-any-return]


def test_world_is_built_identically_every_time() -> None:
    (a, seed_a), (b, seed_b) = build_world(), build_world()
    assert a.canonical() == b.canonical()
    assert seed_a.canonical() == seed_b.canonical()
    assert a.version == 4 and seed_a.version == 1
    assert a.canonical() != seed_a.canonical()


def test_every_response_matches_its_own_contract(backend: SandboxBackend) -> None:
    calls: dict[str, dict[str, Any]] = {
        "get_order": {"order_id": "O-1001"},
        "list_orders": {"customer_id": "C-2"},
        "get_inventory": {"sku": "SKU-TENT"},
        "issue_refund": {"order_id": "O-1001", "amount_cents": 100, "reason": "x"},
        "cancel_order": {"order_id": "O-1005"},
        "update_shipping_address": {"order_id": "O-1006", "address": "1 New Rd"},
        "create_restock_request": {"sku": "SKU-LAMP", "quantity": 3},
        "add_order_note": {"order_id": "O-1001", "note": "hi"},
    }
    assert set(calls) == set(CONTRACTS)
    for name, args in calls.items():
        RESPONSE_MODELS[name].model_validate_json(backend.call(req(name, **args)))


def test_listing_pages_through_all_orders(backend: SandboxBackend) -> None:
    seen, cursor = [], None
    while True:
        args = {"customer_id": "C-2", **({"cursor": cursor} if cursor else {})}
        page = data(backend, "list_orders", **args)
        seen += [o["order_id"] for o in page["orders"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 7 == page["total"]
    assert seen == sorted(seen)


def test_refund_cannot_exceed_the_refundable_balance(backend: SandboxBackend) -> None:
    with pytest.raises(TransportError) as err:
        backend.call(req("issue_refund", order_id="O-1003", amount_cents=6400, reason="x"))
    assert err.value.kind is ErrorKind.TOOL_ERROR
    data(backend, "issue_refund", order_id="O-1003", amount_cents=4400, reason="x")
    assert backend.world.orders["O-1003"].refunded_cents == 6400


@pytest.mark.parametrize(
    ("order_id", "message"), [("O-1004", "shipped"), ("O-1001", "delivered"), ("O-9", "not found")]
)
def test_cancel_rules(backend: SandboxBackend, order_id: str, message: str) -> None:
    with pytest.raises(TransportError, match=message):
        backend.call(req("cancel_order", order_id=order_id))


def test_cancelling_twice_is_an_error(backend: SandboxBackend) -> None:
    backend.call(req("cancel_order", order_id="O-1005"))
    with pytest.raises(TransportError, match="already cancelled"):
        backend.call(req("cancel_order", order_id="O-1005"))


def test_bad_arguments_are_a_tool_error_not_a_crash(backend: SandboxBackend) -> None:
    for args in ({}, {"order_id": "O-1001", "amount_cents": -5, "reason": "x"}, {"oops": 1}):
        with pytest.raises(TransportError) as err:
            backend.call(req("issue_refund", **args))
        assert err.value.kind is ErrorKind.TOOL_ERROR
    with pytest.raises(TransportError, match="unknown tool"):
        backend.call(req("drop_tables"))


def test_writes_advance_the_version_and_reads_do_not(backend: SandboxBackend) -> None:
    def version(name: str, **args: Any) -> int:
        return int(json.loads(backend.call(req(name, **args)))["meta"]["version"])

    assert version("get_order", order_id="O-1001") == 4
    assert version("add_order_note", order_id="O-1001", note="x") == 5
    assert version("get_order", order_id="O-1001") == 5


def test_idempotency_key_replays_the_stored_response(backend: SandboxBackend) -> None:
    def refund(key: str | None) -> str:
        return backend.call(
            ToolRequest(
                "issue_refund",
                {"order_id": "O-1002", "amount_cents": 500, "reason": "x"},
                call_id="c",
                idempotency_key=key,
            )
        )

    assert refund("k1") == refund("k1")
    assert len(backend.world.refunds) == 2  # one background refund plus this one
    refund("k2")
    refund(None)
    assert len(backend.world.refunds) == 4


def test_stale_read_serves_the_seed_snapshot(backend: SandboxBackend, clock: VirtualClock) -> None:
    request = req("get_inventory", sku="SKU-TENT")
    stale = json.loads(backend.call_stale(request) or "")
    fresh = json.loads(backend.call(request))
    assert (stale["data"]["available"], fresh["data"]["available"]) == (14, 9)
    assert stale["meta"]["version"] == 1 and fresh["meta"]["version"] == 4
    assert clock.now() - stale["meta"]["as_of"] == 3600
    assert backend.call_stale(req("cancel_order", order_id="O-1005")) is None


def test_tool_specs_are_valid_function_definitions() -> None:
    specs = tool_specs()
    assert [s["function"]["name"] for s in specs] == list(CONTRACTS)
    refund = next(s for s in specs if s["function"]["name"] == "issue_refund")["function"]
    assert refund["parameters"]["required"] == ["order_id", "amount_cents", "reason"]
    assert refund["parameters"]["additionalProperties"] is False
