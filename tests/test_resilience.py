from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from faultline.clock import VirtualClock
from faultline.core import ErrorKind, ToolRequest, Trace, TransportError
from faultline.faults import FaultKind
from faultline.injector import FaultInjector
from faultline.policy import Policy, Rule
from faultline.resilience import (
    ContractValidation,
    FreshnessGuard,
    IdempotencyKeys,
    PageShape,
    PaginationGuard,
    Retry,
    RetryPolicy,
)
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.contracts import WRITE_TOOLS
from tests.conftest import FakeTool, req


def failing(n: int, kind: ErrorKind, **kw: float) -> FakeTool:
    """A tool that fails the first ``n`` calls."""
    count = {"n": 0}

    def reply(_: ToolRequest) -> object:
        count["n"] += 1
        return TransportError(kind, "boom", **kw) if count["n"] <= n else {"data": {}}

    return FakeTool(reply)


def test_retry_backs_off_exponentially(clock: VirtualClock) -> None:
    tool = failing(3, ErrorKind.UNAVAILABLE)
    Retry(tool, RetryPolicy(), clock).call(req())
    assert [r.attempt for r in tool.requests] == [1, 2, 3, 4]
    assert clock.elapsed == 0.5 + 1.0 + 2.0


def test_retry_gives_up_after_max_attempts(clock: VirtualClock) -> None:
    tool = failing(10, ErrorKind.UNAVAILABLE)
    with pytest.raises(TransportError):
        Retry(tool, RetryPolicy(max_attempts=3), clock).call(req())
    assert len(tool.requests) == 3


def test_retry_does_not_retry_tool_errors(clock: VirtualClock) -> None:
    tool = failing(1, ErrorKind.TOOL_ERROR)
    with pytest.raises(TransportError):
        Retry(tool, RetryPolicy(), clock).call(req())
    assert len(tool.requests) == 1


def test_retry_after_is_honoured_only_when_asked(clock: VirtualClock) -> None:
    Retry(failing(1, ErrorKind.RATE_LIMITED, retry_after_s=30), RetryPolicy(), clock).call(req())
    assert clock.elapsed == 30

    blind = VirtualClock()
    Retry(
        failing(1, ErrorKind.RATE_LIMITED, retry_after_s=30),
        RetryPolicy(honor_retry_after=False),
        blind,
    ).call(req())
    assert blind.elapsed == 0.5


def test_retry_respects_its_deadline(clock: VirtualClock) -> None:
    tool = failing(5, ErrorKind.RATE_LIMITED, retry_after_s=50)
    with pytest.raises(TransportError):
        Retry(tool, RetryPolicy(deadline_s=120), clock).call(req())
    assert len(tool.requests) == 3
    assert clock.elapsed == 100


def test_retry_records_each_attempt(clock: VirtualClock) -> None:
    trace = Trace(clock)
    Retry(failing(2, ErrorKind.TIMEOUT), RetryPolicy(), clock, trace).call(req())
    assert [e["delay_s"] for e in trace.events] == [0.5, 1.0]


def test_idempotency_key_is_stable_across_retries_and_unique_per_call(clock: VirtualClock) -> None:
    tool = failing(1, ErrorKind.TIMEOUT)
    stack = IdempotencyKeys(Retry(tool, RetryPolicy(), clock), write_tools={"pay"}, scope="s")
    stack.call(req("pay", call_id="c1"))
    stack.call(req("pay", call_id="c2"))
    stack.call(req("read", call_id="c3"))
    assert [r.idempotency_key for r in tool.requests] == ["s:c1", "s:c1", "s:c2", None]


def lost_response_stack(
    backend: SandboxBackend, clock: VirtualClock, *, keys: bool
) -> IdempotencyKeys | Retry:
    """A write whose first response is lost, behind a retry, with or without keys."""
    network = FaultInjector(
        backend,
        Policy(rules=[Rule(fault=FaultKind.TIMEOUT_AFTER_COMMIT, tool="issue_refund")]),
        clock,
    )
    retry = Retry(network, RetryPolicy(), clock)
    return IdempotencyKeys(retry, write_tools=WRITE_TOOLS, scope="t") if keys else retry


REFUND = {"order_id": "O-1002", "amount_cents": 1500, "reason": "late"}


def test_blind_retry_of_a_lost_response_refunds_twice(
    backend: SandboxBackend, clock: VirtualClock
) -> None:
    lost_response_stack(backend, clock, keys=False).call(req("issue_refund", **REFUND))
    assert backend.world.orders["O-1002"].refunded_cents == 3000


def test_idempotency_key_makes_the_same_retry_safe(
    backend: SandboxBackend, clock: VirtualClock
) -> None:
    text = lost_response_stack(backend, clock, keys=True).call(req("issue_refund", **REFUND))
    assert backend.world.orders["O-1002"].refunded_cents == 1500
    assert json.loads(text)["data"]["refund_id"] == backend.world.refunds[-1].refund_id
    assert backend.executed == ["issue_refund"]


class Thing(BaseModel):
    id: str
    count: int


def test_contract_accepts_extra_fields() -> None:
    guard = ContractValidation(FakeTool({"id": "a", "count": 1, "new_field": True}), {"t": Thing})
    assert json.loads(guard.call(req("t")))["new_field"] is True


def test_contract_rejects_missing_field_and_bad_json() -> None:
    with pytest.raises(TransportError) as drift:
        ContractValidation(FakeTool({"identifier": "a", "count": 1}), {"t": Thing}).call(req("t"))
    assert drift.value.kind is ErrorKind.CONTRACT_VIOLATION
    assert "id" in drift.value.message

    with pytest.raises(TransportError) as broken:
        ContractValidation(FakeTool('{"id": "a", "cou'), {"t": Thing}).call(req("t"))
    assert broken.value.kind is ErrorKind.MALFORMED_RESPONSE


def test_contract_violation_on_a_write_says_the_write_was_applied() -> None:
    guard = ContractValidation(FakeTool({"count": 1}), {"t": Thing}, write_tools={"t"})
    with pytest.raises(TransportError) as err:
        guard.call(req("t"))
    assert "write itself was applied" in err.value.message


def test_freshness_rejects_old_as_of(clock: VirtualClock) -> None:
    old = {"data": {}, "meta": {"version": 5, "as_of": clock.now() - 600}}
    with pytest.raises(TransportError) as err:
        FreshnessGuard(FakeTool(old), clock, max_staleness_s=60).call(req())
    assert err.value.kind is ErrorKind.STALE_RESPONSE


def test_freshness_rejects_going_back_in_versions(clock: VirtualClock) -> None:
    versions = iter([7, 6])
    tool = FakeTool(
        lambda _: {"data": {}, "meta": {"version": next(versions), "as_of": clock.now()}}
    )
    guard = FreshnessGuard(tool, clock)
    guard.call(req())
    with pytest.raises(TransportError) as err:
        guard.call(req())
    assert "behind version 7" in err.value.message


def test_freshness_ignores_responses_without_meta(clock: VirtualClock) -> None:
    assert FreshnessGuard(FakeTool({"anything": 1}), clock).call(req()) == '{"anything": 1}'


SHAPES = {"list": PageShape(items_key="items")}


def page(items: list[int], cursor: str | None, total: int) -> dict[str, object]:
    return {"data": {"items": items, "next_cursor": cursor, "total": total}}


def test_pagination_accepts_a_complete_listing() -> None:
    pages = iter([page([1, 2], "2", 3), page([3], None, 3)])
    guard = PaginationGuard(FakeTool(lambda _: next(pages)), SHAPES)
    guard.call(req("list", who="a"))
    guard.call(req("list", who="a", cursor="2"))


def test_pagination_rejects_an_early_end() -> None:
    guard = PaginationGuard(FakeTool(page([1, 2], None, 5)), SHAPES)
    with pytest.raises(TransportError) as err:
        guard.call(req("list", who="a"))
    assert err.value.kind is ErrorKind.INCOMPLETE_PAGE
    assert "2 of 5" in err.value.message


def test_pagination_counts_each_listing_separately() -> None:
    pages = iter([page([1, 2], "2", 3), page([9], None, 1), page([3], None, 3)])
    guard = PaginationGuard(FakeTool(lambda _: next(pages)), SHAPES)
    guard.call(req("list", who="a"))
    guard.call(req("list", who="b"))
    guard.call(req("list", who="a", cursor="2"))
