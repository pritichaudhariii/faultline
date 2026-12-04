"""Run episodes: one task, one fault, one strategy, one agent, one fresh world."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from typing import Any

from faultline.agents.base import Agent
from faultline.bench.scoring import score
from faultline.bench.strategies import Strategy, build_stack
from faultline.clock import VirtualClock
from faultline.core import Trace
from faultline.faults import FaultKind
from faultline.injector import FaultInjector
from faultline.policy import Policy, Rule
from faultline.sandbox.backend import SandboxBackend
from faultline.sandbox.contracts import CONTRACTS
from faultline.sandbox.tasks import TASKS, Task
from faultline.sandbox.world import EPISODE_START, build_world

NO_FAULT = "none"


@dataclass(slots=True)
class Episode:
    task: str
    fault: str
    strategy: str
    agent: str
    outcome: str
    status: str
    answer: str
    note: str
    state_ok: bool
    answer_ok: bool
    duplicate_writes: int
    unexpected_writes: int
    fault_reached: bool
    tool_calls: int
    retries: int
    backend_executions: int
    virtual_seconds: float
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    trace: list[dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.task, self.fault, self.strategy)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def policy_for(task: Task, fault: FaultKind | None) -> Policy | None:
    """The single-rule policy that aims ``fault`` at this task, or None if it does not apply."""
    if fault is None:
        return Policy.none()
    tool = task.target(fault)
    if tool is None:
        return None
    if fault is FaultKind.SCHEMA_DRIFT:
        # A renamed field stays renamed: this is a deploy, not a blip.
        rule = Rule(fault=fault, tool=tool, times=None, params={"rename": CONTRACTS[tool].drift})
    else:
        rule = Rule(fault=fault, tool=tool, times=1)
    return Policy(rules=[rule])


def cells(
    tasks: Iterable[Task] = TASKS,
    faults: Iterable[FaultKind | None] = (None, *FaultKind),
    strategies: Iterable[Strategy] = tuple(Strategy),
) -> Iterator[tuple[Task, FaultKind | None, Strategy]]:
    """Every (task, fault, strategy) combination where the fault applies to the task."""
    faults, strategies = list(faults), list(strategies)
    for task in tasks:
        for fault in faults:
            if policy_for(task, fault) is None:
                continue
            for strategy in strategies:
                yield task, fault, strategy


def run_episode(task: Task, fault: FaultKind | None, strategy: Strategy, agent: Agent) -> Episode:
    policy = policy_for(task, fault)
    if policy is None:
        raise ValueError(f"{fault} does not apply to {task.id}")

    world, seed = build_world()
    initial = world.clone()
    clock = VirtualClock(EPISODE_START)
    trace = Trace(clock)
    backend = SandboxBackend(world, seed, clock)
    network = FaultInjector(backend, policy, clock, stale_source=backend.call_stale, trace=trace)
    stack = build_stack(strategy, network, clock, trace, scope=task.id)

    result = agent.run(task, stack, trace)
    verdict = score(task, initial, world, result)

    return Episode(
        task=task.id,
        fault=fault.value if fault else NO_FAULT,
        strategy=strategy.value,
        agent=agent.name,
        outcome=verdict.outcome.value,
        status=result.status,
        answer=result.answer,
        note=result.note,
        state_ok=verdict.state_ok,
        answer_ok=verdict.answer_ok,
        duplicate_writes=verdict.duplicate_writes,
        unexpected_writes=verdict.unexpected_writes,
        fault_reached=any(e["event"] == "fault" and e["applied"] for e in trace.events),
        tool_calls=result.tool_calls,
        retries=trace.count("retry"),
        backend_executions=len(backend.executed),
        virtual_seconds=round(clock.elapsed, 3),
        llm_calls=result.llm_calls,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        trace=trace.events,
    )


def run_matrix(
    agent: Agent,
    *,
    tasks: Iterable[Task] = TASKS,
    faults: Iterable[FaultKind | None] = (None, *FaultKind),
    strategies: Iterable[Strategy] = tuple(Strategy),
    skip: Callable[[tuple[str, str, str]], bool] | None = None,
    on_episode: Callable[[Episode], None] | None = None,
) -> list[Episode]:
    episodes = []
    for task, fault, strategy in cells(tasks, faults, strategies):
        key = (task.id, fault.value if fault else NO_FAULT, strategy.value)
        if skip is not None and skip(key):
            continue
        episode = run_episode(task, fault, strategy, agent)
        episodes.append(episode)
        if on_episode is not None:
            on_episode(episode)
    return episodes
