"""Core types shared by every layer.

Everything between an agent and a tool is a :class:`ToolTransport`: the backend, the
fault injector and each resilience guard all expose the same ``call(request) -> str``.
The return value is the *wire text* of the response, not a parsed object, because
several faults (truncation, schema drift) only exist at the wire level and a guard
must be able to see exactly what a client would have received.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from faultline.clock import Clock


class ErrorKind(StrEnum):
    """What a caller can observe when a tool call does not return a usable response."""

    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    MALFORMED_RESPONSE = "malformed_response"
    CONTRACT_VIOLATION = "contract_violation"
    STALE_RESPONSE = "stale_response"
    INCOMPLETE_PAGE = "incomplete_page"
    TOOL_ERROR = "tool_error"


class TransportError(Exception):
    """A tool call failed, or a guard refused its response.

    ``TOOL_ERROR`` is the tool itself rejecting the request (bad arguments, a business
    rule). Every other kind is a property of the path between caller and tool.
    """

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after_s = retry_after_s

    def to_payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"type": self.kind.value, "message": self.message}
        if self.retry_after_s is not None:
            error["retry_after_s"] = round(self.retry_after_s, 3)
        return {"error": error}


@dataclass(frozen=True, slots=True)
class ToolRequest:
    """One attempt at one logical tool call.

    ``call_id`` identifies the logical call as the agent issued it and stays the same
    across retries; ``attempt`` counts the tries. ``idempotency_key`` travels like a
    header: the agent never sees it, a guard stamps it and the backend honours it.
    """

    name: str
    args: Mapping[str, Any]
    call_id: str
    idempotency_key: str | None = None
    attempt: int = 1


class ToolTransport(Protocol):
    def call(self, request: ToolRequest) -> str:
        """Return the response wire text, or raise :class:`TransportError`."""
        ...


@dataclass
class Trace:
    """Append-only event log for one episode. Each event is a flat JSON-safe dict."""

    clock: Clock | None = None
    events: list[dict[str, Any]] = field(default_factory=list)

    def emit(self, event: str, **fields: Any) -> None:
        record: dict[str, Any] = {"event": event}
        if self.clock is not None:
            record["t"] = round(self.clock.now(), 3)
        record.update(fields)
        self.events.append(record)

    def count(self, event: str) -> int:
        return sum(1 for e in self.events if e["event"] == event)


def canonical_args(args: Mapping[str, Any]) -> str:
    """Stable string form of call arguments, used as a cache and dedupe key."""
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
