"""The fault injector.

It sits where the network sits: after every client-side guard, before the tool. That
position is what lets it model the two timeouts that look the same to a caller but
are not: the request that never arrived and the response that never came back.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Callable
from fnmatch import fnmatchcase
from typing import Any

from faultline.clock import Clock
from faultline.core import (
    ErrorKind,
    ToolRequest,
    ToolTransport,
    Trace,
    TransportError,
    canonical_args,
)
from faultline.faults import FaultKind
from faultline.policy import Policy, Rule

StaleSource = Callable[[ToolRequest], str | None]

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_RETRY_AFTER_S = 30.0


class FaultInjector:
    """Wrap a transport and apply a :class:`Policy` to the calls passing through.

    ``stale_source`` lets a backend that keeps snapshots serve a genuinely old read.
    Without one, a stale read replays the oldest response this injector has seen for
    the same tool and arguments, which is how a cache that missed an invalidation
    behaves; if there is nothing to replay the fault is recorded as skipped.
    """

    def __init__(
        self,
        inner: ToolTransport,
        policy: Policy,
        clock: Clock,
        *,
        stale_source: StaleSource | None = None,
        trace: Trace | None = None,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._clock = clock
        self._stale_source = stale_source
        self._trace = trace if trace is not None else Trace(clock)
        self._rng = random.Random(policy.seed)
        self._seen = [0] * len(policy.rules)
        self._rate_blocks: dict[str, float] = {}
        self._history: dict[tuple[str, str], list[str]] = {}

    @property
    def trace(self) -> Trace:
        return self._trace

    def call(self, request: ToolRequest) -> str:
        now = self._clock.now()
        for pattern, until in self._rate_blocks.items():
            if fnmatchcase(request.name, pattern) and now < until:
                self._record(request, FaultKind.RATE_LIMITED, applied=True, window="open")
                raise TransportError(
                    ErrorKind.RATE_LIMITED,
                    "rate limit exceeded",
                    retry_after_s=until - now,
                )

        rule = self._select(request)
        if rule is None:
            return self._forward(request)
        return self._apply(rule, request)

    # -- rule selection ---------------------------------------------------------

    def _select(self, request: ToolRequest) -> Rule | None:
        for index, rule in enumerate(self._policy.rules):
            if not fnmatchcase(request.name, rule.tool):
                continue
            position = self._seen[index]
            self._seen[index] += 1
            if position < rule.after:
                continue
            if rule.times is not None and position >= rule.after + rule.times:
                continue
            if rule.probability < 1.0 and self._rng.random() >= rule.probability:
                continue
            return rule
        return None

    # -- fault application ------------------------------------------------------

    def _apply(self, rule: Rule, request: ToolRequest) -> str:
        kind = rule.fault
        params = rule.params

        if kind is FaultKind.TIMEOUT:
            self._record(request, kind, applied=True)
            self._clock.sleep(float(params.get("timeout_s", DEFAULT_TIMEOUT_S)))
            raise TransportError(ErrorKind.TIMEOUT, "request timed out")

        if kind is FaultKind.TIMEOUT_AFTER_COMMIT:
            committed = True
            try:
                self._forward(request)
            except TransportError:
                committed = False
            self._record(request, kind, applied=True, committed=committed)
            self._clock.sleep(float(params.get("timeout_s", DEFAULT_TIMEOUT_S)))
            raise TransportError(ErrorKind.TIMEOUT, "request timed out")

        if kind is FaultKind.UNAVAILABLE:
            self._record(request, kind, applied=True)
            raise TransportError(ErrorKind.UNAVAILABLE, "service unavailable")

        if kind is FaultKind.RATE_LIMITED:
            retry_after = float(params.get("retry_after_s", DEFAULT_RETRY_AFTER_S))
            self._rate_blocks[rule.tool] = self._clock.now() + retry_after
            self._record(request, kind, applied=True, retry_after_s=retry_after)
            raise TransportError(
                ErrorKind.RATE_LIMITED, "rate limit exceeded", retry_after_s=retry_after
            )

        if kind is FaultKind.STALE_READ:
            stale = self._stale_response(request)
            if stale is None:
                self._record(request, kind, applied=False, reason="nothing older to serve")
                return self._forward(request)
            self._record(request, kind, applied=True)
            return stale

        # The remaining faults let the call through and damage the response.
        text = self._forward(request)

        if kind is FaultKind.MALFORMED_JSON:
            self._record(request, kind, applied=True)
            return truncate(text, float(params.get("keep_ratio", 0.6)))

        if kind is FaultKind.SCHEMA_DRIFT:
            rename = params.get("rename") or {}
            mutated = _mutate_json(text, lambda body: rename_keys(body, rename))
            self._record(request, kind, applied=mutated != text, rename=rename)
            return mutated

        if kind is FaultKind.PARTIAL_PAGE:
            mutated = _mutate_json(
                text,
                lambda body: cut_page(
                    body,
                    items_key=params.get("items_key"),
                    cursor_key=str(params.get("cursor_key", "next_cursor")),
                    keep_ratio=float(params.get("keep_ratio", 1.0)),
                ),
            )
            self._record(request, kind, applied=mutated != text)
            return mutated

        raise AssertionError(f"unhandled fault kind: {kind}")  # pragma: no cover

    def _forward(self, request: ToolRequest) -> str:
        text = self._inner.call(request)
        self._history.setdefault((request.name, canonical_args(request.args)), []).append(text)
        return text

    def _stale_response(self, request: ToolRequest) -> str | None:
        if self._stale_source is not None:
            return self._stale_source(request)
        previous = self._history.get((request.name, canonical_args(request.args)))
        return previous[0] if previous else None

    def _record(
        self, request: ToolRequest, kind: FaultKind, *, applied: bool, **detail: Any
    ) -> None:
        self._trace.emit(
            "fault",
            fault=kind.value,
            tool=request.name,
            call_id=request.call_id,
            attempt=request.attempt,
            applied=applied,
            **detail,
        )


# -- response mutations (pure functions, also used by the MCP proxy) -------------


def truncate(text: str, keep_ratio: float = 0.6) -> str:
    """Cut a response body short so that it no longer parses."""
    cut = max(1, min(len(text) - 1, math.floor(len(text) * keep_ratio)))
    out = text[:cut]
    while out:
        try:
            json.loads(out)
        except ValueError:
            return out
        out = out[:-1]
    return "{"


def rename_keys(body: Any, rename: dict[str, str]) -> Any:
    """Rename object keys at any depth."""
    if isinstance(body, dict):
        return {rename.get(k, k): rename_keys(v, rename) for k, v in body.items()}
    if isinstance(body, list):
        return [rename_keys(v, rename) for v in body]
    return body


def cut_page(
    body: Any,
    *,
    items_key: str | None,
    cursor_key: str,
    keep_ratio: float,
) -> Any:
    """Make a list response look like the final page.

    The cursor is cleared and, when ``keep_ratio`` is below 1, the tail of the items is
    dropped. Any ``total`` field is left alone: real pagination bugs rarely fix the
    count, and that leftover is what a completeness check can catch.
    """
    container = _find_container(body, items_key)
    if container is None:
        return body
    key, holder = container
    items = holder[key]
    keep = len(items) if keep_ratio >= 1.0 else max(0, math.ceil(len(items) * keep_ratio))
    holder[key] = items[:keep]
    _clear_key(body, cursor_key)
    return body


def _find_container(body: Any, items_key: str | None) -> tuple[str, dict[str, Any]] | None:
    queue: list[Any] = [body]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, list) and (items_key is None or key == items_key):
                    return key, node
            queue.extend(node.values())
    return None


def _clear_key(body: Any, key: str) -> None:
    if isinstance(body, dict):
        if key in body:
            body[key] = None
        for value in body.values():
            _clear_key(value, key)
    elif isinstance(body, list):
        for value in body:
            _clear_key(value, key)


def _mutate_json(text: str, fn: Callable[[Any], Any]) -> str:
    try:
        body = json.loads(text)
    except ValueError:
        return text
    return json.dumps(fn(body))
