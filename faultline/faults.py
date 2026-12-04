"""The fault taxonomy.

Each fault is something a real tool integration does in production. The catalogue
records, for every fault, whether the caller can tell that something went wrong.
That one property decides where the defence has to live: a loud fault can be handled
by anything that reads the error, a silent one only by a check that knows what a
correct response looks like.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class FaultKind(StrEnum):
    TIMEOUT = "timeout"
    TIMEOUT_AFTER_COMMIT = "timeout_after_commit"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    MALFORMED_JSON = "malformed_json"
    SCHEMA_DRIFT = "schema_drift"
    STALE_READ = "stale_read"
    PARTIAL_PAGE = "partial_page"


@dataclass(frozen=True, slots=True)
class FaultInfo:
    kind: FaultKind
    summary: str
    caller_sees: str
    loud: bool
    real_world: str
    defence: str


CATALOGUE: dict[FaultKind, FaultInfo] = {
    info.kind: info
    for info in (
        FaultInfo(
            FaultKind.TIMEOUT,
            "The request is lost before the tool runs.",
            "a timeout",
            True,
            "dropped connection, overloaded upstream, cold start",
            "retry",
        ),
        FaultInfo(
            FaultKind.TIMEOUT_AFTER_COMMIT,
            "The tool runs and commits, then the response is lost.",
            "a timeout, identical to the one above",
            True,
            "load balancer idle timeout, client deadline shorter than the write",
            "retry with an idempotency key",
        ),
        FaultInfo(
            FaultKind.UNAVAILABLE,
            "The tool answers with a transient server error.",
            "a 503-style error",
            True,
            "deploy in progress, dependency outage",
            "retry with backoff",
        ),
        FaultInfo(
            FaultKind.RATE_LIMITED,
            "The tool rejects calls until a retry-after window has passed.",
            "a 429-style error carrying retry_after_s",
            True,
            "per-key quota, burst limit",
            "retry that honours retry-after",
        ),
        FaultInfo(
            FaultKind.MALFORMED_JSON,
            "The tool runs, but the response body is cut off mid-document.",
            "text that does not parse",
            True,
            "proxy body limit, interrupted stream",
            "parse check, then retry with an idempotency key",
        ),
        FaultInfo(
            FaultKind.SCHEMA_DRIFT,
            "The response is valid JSON but a field has been renamed.",
            "a well-formed response with a different shape",
            False,
            "upstream deploy, API version change",
            "response contract validation (detects, cannot repair)",
        ),
        FaultInfo(
            FaultKind.STALE_READ,
            "A read is served from an old snapshot.",
            "a well-formed, plausible, outdated response",
            False,
            "lagging replica, cache that missed an invalidation",
            "freshness check on as_of and version, then retry",
        ),
        FaultInfo(
            FaultKind.PARTIAL_PAGE,
            "A list response loses its continuation cursor.",
            "a well-formed page that looks like the last one",
            False,
            "pagination bug, silent result cap",
            "completeness check against the reported total, then retry",
        ),
    )
}
