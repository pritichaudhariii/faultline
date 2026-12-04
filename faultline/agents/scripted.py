"""The scripted agent.

It runs each task's reference script: the right calls in the right order, with no
model in the loop. Because it never makes a reasoning mistake, any failure it shows
is caused by the fault and the transport stack alone. That makes it the control for
the LLM runs, and it is cheap and deterministic enough to gate CI on.

The script has no defensive code. A transport error or an unreadable response ends
the task and is reported as a failure, which is what an unhandled exception does in
a real integration.
"""

from __future__ import annotations

import json
from typing import Any

from faultline.agents.base import AgentResult
from faultline.core import ToolRequest, ToolTransport, Trace, TransportError
from faultline.sandbox.tasks import Task


class _Client:
    def __init__(self, transport: ToolTransport, trace: Trace) -> None:
        self._transport = transport
        self._trace = trace
        self.calls = 0

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        self.calls += 1
        request = ToolRequest(name=name, args=args, call_id=f"c{self.calls}")
        self._trace.emit("tool_call", call_id=request.call_id, tool=name, args=args)
        try:
            text = self._transport.call(request)
        except TransportError as exc:
            self._trace.emit("tool_error", call_id=request.call_id, error=exc.kind.value)
            raise
        self._trace.emit("tool_result", call_id=request.call_id)
        data = json.loads(text)["data"]
        if not isinstance(data, dict):
            raise TypeError("response data is not an object")
        return data


class ScriptedAgent:
    name = "scripted"

    def run(self, task: Task, tools: ToolTransport, trace: Trace) -> AgentResult:
        client = _Client(tools, trace)
        try:
            answer = task.script(client)
        except TransportError as exc:
            return AgentResult("failed", "", f"{exc.kind.value}: {exc.message}", client.calls)
        except (ValueError, KeyError, TypeError) as exc:
            return AgentResult(
                "failed", "", f"unusable response ({type(exc).__name__}: {exc})", client.calls
            )
        return AgentResult("completed", answer, tool_calls=client.calls)
