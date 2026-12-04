"""The agent interface the benchmark drives."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from faultline.core import ToolTransport, Trace
from faultline.sandbox.tasks import Task

Status = Literal["completed", "failed"]


@dataclass(slots=True)
class AgentResult:
    """What the agent says happened. Scoring compares this claim with the world."""

    status: Status
    answer: str
    note: str = ""
    tool_calls: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class Agent(Protocol):
    name: str

    def run(self, task: Task, tools: ToolTransport, trace: Trace) -> AgentResult: ...
