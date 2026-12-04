from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from faultline.clock import VirtualClock
from faultline.core import ToolRequest, TransportError
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.world import EPISODE_START, build_world


class FakeTool:
    """A transport that returns scripted replies and records what reached it."""

    def __init__(self, reply: Callable[[ToolRequest], Any] | Any = None) -> None:
        self.requests: list[ToolRequest] = []
        self._reply = reply if reply is not None else {"data": {"ok": True}}

    def call(self, request: ToolRequest) -> str:
        self.requests.append(request)
        reply = self._reply(request) if callable(self._reply) else self._reply
        if isinstance(reply, TransportError):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def req(name: str = "get_thing", call_id: str = "c1", **args: Any) -> ToolRequest:
    return ToolRequest(name=name, args=args, call_id=call_id)


@pytest.fixture
def clock() -> VirtualClock:
    return VirtualClock(EPISODE_START)


@pytest.fixture
def backend(clock: VirtualClock) -> SandboxBackend:
    world, seed = build_world()
    return SandboxBackend(world, seed, clock)
