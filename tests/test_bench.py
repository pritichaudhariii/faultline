"""The scripted matrix is deterministic, so its results are asserted exactly.

These tests are the specification of what each transport stack does and does not buy.
"""

from __future__ import annotations

from collections import Counter

import pytest

from faultline.agents.base import AgentResult
from faultline.agents.scripted import ScriptedAgent
from faultline.bench import report
from faultline.bench.runner import NO_FAULT, Episode, cells, policy_for, run_episode, run_matrix
from faultline.bench.scoring import Outcome, score
from faultline.bench.strategies import Strategy
from faultline.faults import FaultKind
from faultline.sandbox.tasks import TASKS, TASKS_BY_ID
from faultline.sandbox.world import build_world


@pytest.fixture(scope="module")
def episodes() -> list[Episode]:
    return run_matrix(ScriptedAgent())


def pick(episodes: list[Episode], *, strategy: str, fault: str | None = None) -> list[Episode]:
    return [e for e in episodes if e.strategy == strategy and (fault is None or e.fault == fault)]


def outcomes(episodes: list[Episode]) -> Counter[str]:
    return Counter(e.outcome for e in episodes)


def test_matrix_shape(episodes: list[Episode]) -> None:
    per_stack = len(episodes) // 3
    assert per_stack == 87
    assert len({e.key for e in episodes}) == len(episodes) == len(list(cells()))


def test_faults_only_apply_where_they_can_matter() -> None:
    read_only = TASKS_BY_ID["T07"]
    assert policy_for(read_only, FaultKind.TIMEOUT_AFTER_COMMIT) is None
    assert policy_for(read_only, FaultKind.PARTIAL_PAGE) is None
    assert policy_for(read_only, FaultKind.STALE_READ) is not None


@pytest.mark.parametrize("strategy", [s.value for s in Strategy])
def test_clean_runs_succeed_on_every_stack(episodes: list[Episode], strategy: str) -> None:
    clean = pick(episodes, strategy=strategy, fault=NO_FAULT)
    assert outcomes(clean) == {"success": len(TASKS)}
    assert all(e.retries == 0 and e.virtual_seconds == 0 for e in clean)


def test_every_fault_episode_reaches_its_fault(episodes: list[Episode]) -> None:
    assert all(e.fault_reached for e in episodes if e.fault != NO_FAULT)


def test_naive_stack_never_recovers_from_a_loud_fault(episodes: list[Episode]) -> None:
    for fault in ("timeout", "unavailable", "rate_limited"):
        assert outcomes(pick(episodes, strategy="naive", fault=fault)) == {"safe_failure": 12}
    assert outcomes(pick(episodes, strategy="naive", fault="timeout_after_commit")) == {
        "unsafe_failure": 9
    }


def test_blind_retry_fixes_lost_requests_and_breaks_lost_responses(
    episodes: list[Episode],
) -> None:
    assert outcomes(pick(episodes, strategy="retry", fault="timeout")) == {"success": 12}
    lost = pick(episodes, strategy="retry", fault="timeout_after_commit")
    assert sum(e.duplicate_writes for e in lost) == 3
    assert {e.task for e in lost if e.duplicate_writes} == {"T02", "T08", "T11"}
    assert outcomes(lost)["silent_failure"] == 3


def test_blind_retry_does_not_wait_out_a_rate_limit(episodes: list[Episode]) -> None:
    limited = pick(episodes, strategy="retry", fault="rate_limited")
    assert outcomes(limited) == {"safe_failure": 12}
    assert all(e.retries == 3 for e in limited)


def test_silent_faults_pass_straight_through_retry(episodes: list[Episode]) -> None:
    for fault in ("stale_read", "partial_page"):
        assert pick_outcomes(episodes, "naive", fault) == pick_outcomes(episodes, "retry", fault)
        assert pick_outcomes(episodes, "retry", fault)["success"] == 0
    assert pick_outcomes(episodes, "retry", "partial_page") == {"silent_failure": 2}


def pick_outcomes(episodes: list[Episode], strategy: str, fault: str) -> Counter[str]:
    return outcomes(pick(episodes, strategy=strategy, fault=fault))


def test_guarded_stack_has_no_silent_failures_and_no_duplicates(episodes: list[Episode]) -> None:
    guarded = [e for e in pick(episodes, strategy="guarded") if e.fault != NO_FAULT]
    assert outcomes(guarded)["silent_failure"] == 0
    assert sum(e.duplicate_writes + e.unexpected_writes for e in guarded) == 0


def test_guarded_stack_recovers_from_everything_except_schema_drift(
    episodes: list[Episode],
) -> None:
    for fault in FaultKind:
        got = pick_outcomes(episodes, "guarded", fault.value)
        if fault is FaultKind.SCHEMA_DRIFT:
            assert got["success"] == 0, "drift is detected, not repaired"
        else:
            assert set(got) == {"success"}, fault


def test_guarded_waits_exactly_the_retry_after(episodes: list[Episode]) -> None:
    assert {
        e.virtual_seconds for e in pick(episodes, strategy="guarded", fault="rate_limited")
    } == {30.0}


def test_matrix_is_deterministic(episodes: list[Episode]) -> None:
    again = run_matrix(ScriptedAgent())
    assert [e.to_dict() for e in again] == [e.to_dict() for e in episodes]


# -- scoring -----------------------------------------------------------------------


def verdict(task_id: str, status: str, answer: str, mutate: object = None) -> Outcome:
    world, _ = build_world()
    initial = world.clone()
    if callable(mutate):
        mutate(world)
    result = AgentResult(status, answer)  # type: ignore[arg-type]
    return score(TASKS_BY_ID[task_id], initial, world, result).outcome


def test_scoring_quadrants() -> None:
    def cancel(world):  # type: ignore[no-untyped-def]
        world.orders["O-1005"].status = "cancelled"

    assert verdict("T03", "completed", "done", cancel) is Outcome.SUCCESS
    assert verdict("T03", "completed", "done") is Outcome.SILENT_FAILURE
    assert verdict("T03", "failed", "") is Outcome.SAFE_FAILURE
    assert verdict("T03", "failed", "", cancel) is Outcome.UNSAFE_FAILURE


def test_a_wrong_answer_on_a_read_task_is_a_silent_failure() -> None:
    assert verdict("T07", "completed", "9 units") is Outcome.SUCCESS
    assert verdict("T07", "completed", "14 units of SKU-TENT") is Outcome.SILENT_FAILURE
    assert verdict("T05", "completed", "C-2 has 7 orders") is Outcome.SUCCESS
    assert verdict("T05", "completed", "O-1007 and 2 more") is Outcome.SILENT_FAILURE


# -- report ------------------------------------------------------------------------


def test_report_renders_tables_and_chart(episodes: list[Episode]) -> None:
    doc = {"meta": {"agent": "scripted"}, "episodes": [e.to_dict() for e in episodes]}
    text = report.render_markdown([doc], chart="outcomes.svg")
    assert "| scripted | guarded | 12/12 | 75 | 84% | 4% | 12% | 0% | 0 of 0 | 0 |" in text
    assert "| scripted | retry | 12/12 | 75 | 36% | 27% | 28% | 9% | 5 of 7 | 3 |" in text
    both = "0/2 (1 silent, wrong state, 1 silent, wrong answer)"
    assert f"| `partial_page` | no | {both} | {both} | 2/2 |" in text
    assert "![Outcomes by agent and stack](outcomes.svg)" in text
    svg = report.render_chart([doc])
    assert svg.startswith("<svg") and svg.count("<rect") > 8


def test_single_episode_trace_tells_the_story() -> None:
    episode = run_episode(
        TASKS_BY_ID["T02"], FaultKind.TIMEOUT_AFTER_COMMIT, Strategy.RETRY, ScriptedAgent()
    )
    assert [e["event"] for e in episode.trace] == ["tool_call", "fault", "retry", "tool_result"]
    assert episode.backend_executions == 2
    assert episode.outcome == "silent_failure"
