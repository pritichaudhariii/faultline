"""The three transport stacks the benchmark compares.

``naive``    nothing between the agent and the (faulty) network.
``retry``    what most code ships with: blind exponential backoff on transient errors,
             no idempotency key, ignores retry-after.
``guarded``  retry that honours retry-after, placed above idempotency keys, plus the
             three response checks (contract, freshness, page completeness).

Read a stack top to bottom as "outermost first". In ``guarded`` the key is stamped
before the retry loop so every attempt of one logical write carries the same key, and
the response checks sit inside the retry loop so a refused response is retried.
"""

from __future__ import annotations

from enum import StrEnum

from faultline.clock import Clock
from faultline.core import ErrorKind, ToolTransport, Trace
from faultline.resilience import (
    TRANSIENT,
    ContractValidation,
    FreshnessGuard,
    IdempotencyKeys,
    PaginationGuard,
    Retry,
    RetryPolicy,
)
from faultline.sandbox.contracts import PAGE_SHAPES, RESPONSE_MODELS, WRITE_TOOLS


class Strategy(StrEnum):
    NAIVE = "naive"
    RETRY = "retry"
    GUARDED = "guarded"


BLIND_RETRY = RetryPolicy(honor_retry_after=False)
GUARDED_RETRY = RetryPolicy(
    retry_on=TRANSIENT
    | {ErrorKind.MALFORMED_RESPONSE, ErrorKind.STALE_RESPONSE, ErrorKind.INCOMPLETE_PAGE}
)


def build_stack(
    strategy: Strategy,
    network: ToolTransport,
    clock: Clock,
    trace: Trace,
    *,
    scope: str,
) -> ToolTransport:
    if strategy is Strategy.NAIVE:
        return network
    if strategy is Strategy.RETRY:
        return Retry(network, BLIND_RETRY, clock, trace)

    checked: ToolTransport = PaginationGuard(network, PAGE_SHAPES)
    checked = FreshnessGuard(checked, clock)
    checked = ContractValidation(checked, RESPONSE_MODELS, write_tools=WRITE_TOOLS)
    retried = Retry(checked, GUARDED_RETRY, clock, trace)
    return IdempotencyKeys(retried, write_tools=WRITE_TOOLS, scope=scope)
