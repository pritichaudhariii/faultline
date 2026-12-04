from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultline.agents.llm import LLMAgent
from faultline.agents.providers import ChatClient, ChatTurn, ToolCall, _parse
from faultline.bench.runner import run_episode
from faultline.bench.strategies import Strategy
from faultline.cli import main
from faultline.faults import FaultKind
from faultline.sandbox.tasks import TASKS_BY_ID


def turn(*calls: tuple[str, dict[str, Any]], content: str = "") -> ChatTurn:
    tool_calls = tuple(
        ToolCall(f"id{i}", name, json.dumps(args)) for i, (name, args) in enumerate(calls)
    )
    message = {"role": "assistant", "content": content, "tool_calls": [c.id for c in tool_calls]}
    return ChatTurn(message, content, tool_calls, prompt_tokens=10, completion_tokens=2)


class ScriptedModel:
    """Stands in for a chat endpoint: replays turns and keeps what it was sent."""

    spec = "fake:model"

    def __init__(self, *turns: ChatTurn) -> None:
        self._turns = list(turns)
        self.seen: list[list[dict[str, Any]]] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatTurn:
        self.seen.append(list(messages))
        return self._turns.pop(0)


def agent(model: ScriptedModel) -> LLMAgent:
    return LLMAgent(model)  # type: ignore[arg-type]


REFUND = ("issue_refund", {"order_id": "O-1002", "amount_cents": 1500, "reason": "late"})


def test_llm_agent_completes_a_task() -> None:
    model = ScriptedModel(
        turn(REFUND), turn(("finish", {"status": "completed", "answer": "RF-5002"}))
    )
    episode = run_episode(TASKS_BY_ID["T02"], None, Strategy.NAIVE, agent(model))
    assert episode.outcome == "success"
    assert (episode.llm_calls, episode.tool_calls, episode.prompt_tokens) == (2, 1, 20)
    tool_message = model.seen[1][-1]
    assert tool_message["role"] == "tool" and "RF-5002" in tool_message["content"]


def test_model_that_reissues_a_timed_out_refund_pays_twice() -> None:
    """The failure the benchmark is named for, reproduced with a scripted model."""
    model = ScriptedModel(
        turn(REFUND), turn(REFUND), turn(("finish", {"status": "completed", "answer": "RF-5003"}))
    )
    episode = run_episode(
        TASKS_BY_ID["T02"], FaultKind.TIMEOUT_AFTER_COMMIT, Strategy.NAIVE, agent(model)
    )
    error = json.loads(model.seen[1][-1]["content"])["error"]
    assert error == {"type": "timeout", "message": "request timed out"}
    assert (episode.outcome, episode.duplicate_writes) == ("silent_failure", 1)


def test_same_model_behind_the_guarded_stack_pays_once() -> None:
    model = ScriptedModel(
        turn(REFUND), turn(("finish", {"status": "completed", "answer": "RF-5002"}))
    )
    episode = run_episode(
        TASKS_BY_ID["T02"], FaultKind.TIMEOUT_AFTER_COMMIT, Strategy.GUARDED, agent(model)
    )
    assert (episode.outcome, episode.duplicate_writes, episode.retries) == ("success", 0, 1)


def test_bad_tool_arguments_go_back_to_the_model() -> None:
    bad = ChatTurn({"role": "assistant"}, "", (ToolCall("x", "get_order", "{not json"),), 0, 0)
    model = ScriptedModel(bad, turn(("finish", {"status": "failed", "answer": "gave up"})))
    episode = run_episode(TASKS_BY_ID["T07"], None, Strategy.NAIVE, agent(model))
    assert "invalid_arguments" in model.seen[1][-1]["content"]
    assert episode.outcome == "safe_failure"


def test_model_that_never_finishes_is_nudged_then_counted_as_failed() -> None:
    model = ScriptedModel(turn(content="All done!"), turn(content="Really done."))
    episode = run_episode(TASKS_BY_ID["T07"], None, Strategy.NAIVE, agent(model))
    assert model.seen[1][-1] == {"role": "user", "content": "Call finish to end the task."}
    assert (episode.status, episode.note) == ("failed", "stopped without calling finish")


def test_provider_response_parsing() -> None:
    parsed = _parse(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "a", "function": {"name": "get_order", "arguments": "{}"}}
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        }
    )
    assert parsed.tool_calls == (ToolCall("a", "get_order", "{}"),)
    assert (parsed.content, parsed.prompt_tokens, parsed.completion_tokens) == ("", 7, 3)


def test_model_spec_is_validated() -> None:
    with pytest.raises(ValueError, match="<provider>:<model>"):
        ChatClient("not-a-spec")


# -- CLI -----------------------------------------------------------------------------


def test_cli_faults_lists_the_taxonomy(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["faults"]) == 0
    out = capsys.readouterr().out
    assert all(kind.value in out for kind in FaultKind)


def test_cli_episode_prints_a_trace(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(["episode", "--task", "T02", "--fault", "timeout_after_commit", "--strategy", "retry"])
        == 0
    )
    out = capsys.readouterr().out
    assert "committed=true" in out and "duplicate_writes=1" in out and "SILENT_FAILURE" in out


def test_cli_bench_report_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    results, md, svg = tmp_path / "r.json", tmp_path / "r.md", tmp_path / "r.svg"
    assert main(["bench", "--out", str(results), "--tasks", "T02", "T05"]) == 0
    first = json.loads(results.read_text())
    assert first["meta"]["episodes"] == len(first["episodes"]) == 42

    # A second run resumes: nothing is recomputed, nothing is duplicated.
    assert main(["bench", "--out", str(results), "--tasks", "T02", "T05"]) == 0
    assert len(json.loads(results.read_text())["episodes"]) == 42

    assert main(["report", str(results), "--out", str(md), "--chart", str(svg)]) == 0
    assert "![Outcomes by agent and stack](r.svg)" in md.read_text()
    assert svg.read_text().startswith("<svg")

    capsys.readouterr()
    assert main(["gate", str(results), "--strategy", "guarded"]) == 0
    assert main(["gate", str(results), "--strategy", "retry"]) == 1
    assert "GATE FAILED" in capsys.readouterr().out
