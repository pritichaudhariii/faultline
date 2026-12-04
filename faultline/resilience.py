"""Client-side guards.

Each guard is a transport that wraps another transport, so a defence is a stack you
can read top to bottom. They are deliberately small and independent: the benchmark
exists to show which guard buys which outcome, and that only works if each one does
exactly one thing.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from pydantic import BaseModel, ValidationError

from faultline.clock import Clock
from faultline.core import (
    ErrorKind,
    ToolRequest,
    ToolTransport,
    Trace,
    TransportError,
    canonical_args,
)

TRANSIENT: frozenset[ErrorKind] = frozenset(
    {ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE, ErrorKind.RATE_LIMITED}
)


class IdempotencyKeys:
    """Stamp one key per logical write so a retried write cannot commit twice.

    The key is derived from ``call_id``, which the agent loop assigns once per call it
    decides to make. A retry below this guard reuses the key; a second, separate call
    with the same arguments gets a new one. That is a deliberate choice: keying on
    arguments would also dedupe two legitimate identical writes (two $5 refunds).
    """

    def __init__(self, inner: ToolTransport, *, write_tools: Collection[str], scope: str) -> None:
        self._inner = inner
        self._write_tools = frozenset(write_tools)
        self._scope = scope

    def call(self, request: ToolRequest) -> str:
        if request.name in self._write_tools and request.idempotency_key is None:
            request = replace(request, idempotency_key=f"{self._scope}:{request.call_id}")
        return self._inner.call(request)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay_s: float = 0.5
    multiplier: float = 2.0
    max_delay_s: float = 30.0
    honor_retry_after: bool = True
    deadline_s: float | None = 120.0
    retry_on: frozenset[ErrorKind] = TRANSIENT


class Retry:
    """Retry with exponential backoff.

    On its own this guard is unsafe for writes: after a timeout it cannot know whether
    the first attempt committed. It is only correct above :class:`IdempotencyKeys`.
    """

    def __init__(
        self,
        inner: ToolTransport,
        policy: RetryPolicy,
        clock: Clock,
        trace: Trace | None = None,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._clock = clock
        self._trace = trace

    def call(self, request: ToolRequest) -> str:
        policy = self._policy
        started = self._clock.now()
        attempt = 1
        while True:
            try:
                return self._inner.call(replace(request, attempt=attempt))
            except TransportError as exc:
                if exc.kind not in policy.retry_on or attempt >= policy.max_attempts:
                    raise
                delay = min(
                    policy.base_delay_s * policy.multiplier ** (attempt - 1), policy.max_delay_s
                )
                if policy.honor_retry_after and exc.retry_after_s is not None:
                    delay = max(delay, exc.retry_after_s)
                waited = self._clock.now() - started
                if policy.deadline_s is not None and waited + delay > policy.deadline_s:
                    raise
                if self._trace is not None:
                    self._trace.emit(
                        "retry",
                        tool=request.name,
                        call_id=request.call_id,
                        after=exc.kind.value,
                        attempt=attempt,
                        delay_s=round(delay, 3),
                    )
                self._clock.sleep(delay)
                attempt += 1


class ContractValidation:
    """Refuse responses that do not parse or do not match the tool's response model.

    Extra fields are accepted, so an additive upstream change does not break callers;
    a missing or retyped field does. The guard fails closed: it turns a silently
    different response into an explicit error. It detects drift; it cannot repair it.
    """

    def __init__(
        self,
        inner: ToolTransport,
        models: Mapping[str, type[BaseModel]],
        *,
        write_tools: Collection[str] = (),
    ) -> None:
        self._inner = inner
        self._models = models
        self._write_tools = frozenset(write_tools)

    def call(self, request: ToolRequest) -> str:
        text = self._inner.call(request)
        try:
            body = json.loads(text)
        except ValueError as exc:
            raise TransportError(
                ErrorKind.MALFORMED_RESPONSE, f"response is not valid JSON: {exc}"
            ) from exc
        model = self._models.get(request.name)
        if model is None:
            return text
        try:
            model.model_validate(body)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg'].lower()}"
                for err in exc.errors()[:4]
            )
            # A write that answered at all has been applied. Saying so matters: without
            # it the caller reads this as "the write failed" and does it again.
            applied = (
                " The write itself was applied; only its response could not be checked."
                if request.name in self._write_tools
                else ""
            )
            raise TransportError(
                ErrorKind.CONTRACT_VIOLATION,
                f"response does not match the {request.name} contract ({problems}).{applied}",
            ) from exc
        return text


MetaExtractor = Callable[[Any], tuple[float | None, int | None]]


def envelope_meta(body: Any) -> tuple[float | None, int | None]:
    """Read ``meta.as_of`` and ``meta.version`` from a ``{"data", "meta"}`` envelope."""
    meta = body.get("meta") if isinstance(body, dict) else None
    if not isinstance(meta, dict):
        return None, None
    as_of, version = meta.get("as_of"), meta.get("version")
    return (
        float(as_of) if isinstance(as_of, int | float) else None,
        int(version) if isinstance(version, int) else None,
    )


class FreshnessGuard:
    """Refuse reads that are older than allowed or older than something already seen.

    Two independent checks: a bound on ``as_of`` age, and a version high-water mark so
    that a read can never go back in time relative to an earlier response (which is
    what read-your-writes means from the client's side).
    """

    def __init__(
        self,
        inner: ToolTransport,
        clock: Clock,
        *,
        max_staleness_s: float = 60.0,
        extract: MetaExtractor = envelope_meta,
    ) -> None:
        self._inner = inner
        self._clock = clock
        self._max_staleness_s = max_staleness_s
        self._extract = extract
        self._high_water = 0

    def call(self, request: ToolRequest) -> str:
        text = self._inner.call(request)
        try:
            body = json.loads(text)
        except ValueError:
            return text
        as_of, version = self._extract(body)
        if as_of is not None:
            age = self._clock.now() - as_of
            if age > self._max_staleness_s:
                raise TransportError(
                    ErrorKind.STALE_RESPONSE,
                    f"response is {age:.0f}s old (limit {self._max_staleness_s:.0f}s)",
                )
        if version is not None:
            if version < self._high_water:
                raise TransportError(
                    ErrorKind.STALE_RESPONSE,
                    f"response version {version} is behind version {self._high_water} already seen",
                )
            self._high_water = version
        return text


@dataclass(frozen=True, slots=True)
class PageShape:
    """Where a list tool keeps its items, cursor and total."""

    items_key: str
    cursor_key: str = "next_cursor"
    total_key: str = "total"
    cursor_arg: str = "cursor"
    envelope_key: str | None = "data"


class PaginationGuard:
    """Refuse a page that claims to be the last one while the listing is incomplete.

    Counts the items delivered per listing (tool plus arguments, cursor aside) and
    compares against the total the tool reports.
    """

    def __init__(self, inner: ToolTransport, shapes: Mapping[str, PageShape]) -> None:
        self._inner = inner
        self._shapes = shapes
        self._delivered: dict[tuple[str, str], int] = {}

    def call(self, request: ToolRequest) -> str:
        text = self._inner.call(request)
        shape = self._shapes.get(request.name)
        if shape is None:
            return text
        try:
            body: Any = json.loads(text)
        except ValueError:
            return text
        page = (
            body.get(shape.envelope_key) if shape.envelope_key and isinstance(body, dict) else body
        )
        if not isinstance(page, dict):
            return text
        items, total = page.get(shape.items_key), page.get(shape.total_key)
        if not isinstance(items, list) or not isinstance(total, int):
            return text

        listing_args = {k: v for k, v in request.args.items() if k != shape.cursor_arg}
        key = (request.name, canonical_args(listing_args))
        before = self._delivered.get(key, 0) if request.args.get(shape.cursor_arg) else 0
        delivered = before + len(items)
        if page.get(shape.cursor_key) is None and delivered < total:
            raise TransportError(
                ErrorKind.INCOMPLETE_PAGE,
                f"listing ended after {delivered} of {total} items",
            )
        self._delivered[key] = delivered
        return text
