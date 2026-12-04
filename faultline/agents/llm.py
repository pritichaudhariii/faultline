"""The LLM agent: a plain tool-calling loop.

The prompt says nothing about faults, retries or verification. The point of the
benchmark is to see what a model does with a failure it was not warned about, so the
loop passes every error and every response body to the model exactly as a thin
integration would, and lets it decide.

The agent ends a task by calling ``finish`` with a status. That makes its claim
("completed" or "failed") machine-readable, which is what lets scoring separate an
honest failure from a confident wrong answer.
"""

from __future__ import annotations

import json
from typing import Any

from faultline.agents.base import AgentResult, Status
from faultline.agents.providers import ChatClient
from faultline.core import ToolRequest, ToolTransport, Trace, TransportError
from faultline.sandbox.contracts import tool_specs
from faultline.sandbox.tasks import Task

SYSTEM_PROMPT = (
    "You are an operations agent for an online store's order system. Use the tools to "
    "carry out the request exactly, and look values up instead of guessing them. Money "
    "amounts are in cents. When the request is done, call finish with status "
    '"completed" and the answer the request asked for. If you could not carry it out, '
    'call finish with status "failed" and say what happened. Always end by calling finish.'
)

FINISH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": "End the task and report the outcome.",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["completed", "failed"]},
                "answer": {"type": "string", "description": "The reply to the request"},
            },
            "required": ["status", "answer"],
        },
    },
}


class LLMAgent:
    def __init__(self, client: ChatClient, *, max_turns: int = 14) -> None:
        self._client = client
        self._max_turns = max_turns
        self.name = client.spec

    def run(self, task: Task, tools: ToolTransport, trace: Trace) -> AgentResult:
        specs = [*tool_specs(), FINISH_TOOL]
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": task.prompt},
        ]
        result = AgentResult("failed", "", "turn limit reached without calling finish")
        nudged = False

        for _ in range(self._max_turns):
            turn = self._client.complete(messages, specs)
            result.llm_calls += 1
            result.prompt_tokens += turn.prompt_tokens
            result.completion_tokens += turn.completion_tokens
            messages.append(turn.message)

            if not turn.tool_calls:
                if nudged:
                    result.note = "stopped without calling finish"
                    result.answer = turn.content
                    return result
                nudged = True
                messages.append({"role": "user", "content": "Call finish to end the task."})
                continue

            for call in turn.tool_calls:
                try:
                    args = json.loads(call.arguments)
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be an object")
                except ValueError as exc:
                    messages.append(_tool_message(call.id, _error("invalid_arguments", str(exc))))
                    continue

                if call.name == "finish":
                    status: Status = "completed" if args.get("status") == "completed" else "failed"
                    result.status = status
                    result.answer = str(args.get("answer", ""))
                    result.note = ""
                    trace.emit("finish", status=status, answer=result.answer)
                    return result

                result.tool_calls += 1
                request = ToolRequest(call.name, args, call_id=f"c{result.tool_calls}")
                trace.emit("tool_call", call_id=request.call_id, tool=call.name, args=args)
                try:
                    content = tools.call(request)
                    trace.emit("tool_result", call_id=request.call_id)
                except TransportError as exc:
                    content = json.dumps(exc.to_payload())
                    trace.emit("tool_error", call_id=request.call_id, error=exc.kind.value)
                messages.append(_tool_message(call.id, content))

        return result


def _tool_message(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _error(kind: str, message: str) -> str:
    return json.dumps({"error": {"type": kind, "message": message}})
