from __future__ import annotations

import json

import pytest

from faultline.clock import VirtualClock
from faultline.core import ErrorKind, TransportError
from faultline.faults import CATALOGUE, FaultKind
from faultline.injector import FaultInjector, cut_page, rename_keys, truncate
from faultline.policy import Policy, Rule
from tests.conftest import FakeTool, req


def injector(tool: FakeTool, clock: VirtualClock, *rules: Rule, seed: int = 0) -> FaultInjector:
    return FaultInjector(tool, Policy(seed=seed, rules=list(rules)), clock)


def test_no_policy_is_transparent(clock: VirtualClock) -> None:
    tool = FakeTool({"data": {"x": 1}})
    assert json.loads(injector(tool, clock).call(req())) == {"data": {"x": 1}}
    assert len(tool.requests) == 1


def test_timeout_never_reaches_the_tool_and_costs_the_timeout(clock: VirtualClock) -> None:
    tool = FakeTool()
    inj = injector(tool, clock, Rule(fault=FaultKind.TIMEOUT, params={"timeout_s": 12}))
    with pytest.raises(TransportError) as err:
        inj.call(req())
    assert err.value.kind is ErrorKind.TIMEOUT
    assert tool.requests == []
    assert clock.elapsed == 12


def test_timeout_after_commit_runs_the_tool_then_looks_like_a_timeout(clock: VirtualClock) -> None:
    tool = FakeTool()
    inj = injector(tool, clock, Rule(fault=FaultKind.TIMEOUT_AFTER_COMMIT))
    with pytest.raises(TransportError) as err:
        inj.call(req())
    assert err.value.kind is ErrorKind.TIMEOUT
    assert len(tool.requests) == 1
    assert inj.trace.events[0]["committed"] is True


def test_window_after_and_times(clock: VirtualClock) -> None:
    tool = FakeTool()
    inj = injector(tool, clock, Rule(fault=FaultKind.UNAVAILABLE, after=1, times=2))
    results = []
    for _ in range(5):
        try:
            inj.call(req())
            results.append("ok")
        except TransportError:
            results.append("fail")
    assert results == ["ok", "fail", "fail", "ok", "ok"]


def test_tool_pattern_scopes_the_rule(clock: VirtualClock) -> None:
    inj = injector(FakeTool(), clock, Rule(fault=FaultKind.UNAVAILABLE, tool="issue_*"))
    inj.call(req("get_order"))
    with pytest.raises(TransportError):
        inj.call(req("issue_refund"))


def test_first_matching_rule_wins(clock: VirtualClock) -> None:
    inj = injector(
        FakeTool(),
        clock,
        Rule(fault=FaultKind.UNAVAILABLE, tool="get_*"),
        Rule(fault=FaultKind.TIMEOUT, tool="*"),
    )
    with pytest.raises(TransportError) as err:
        inj.call(req("get_order"))
    assert err.value.kind is ErrorKind.UNAVAILABLE


def test_rate_limit_holds_until_the_window_passes(clock: VirtualClock) -> None:
    tool = FakeTool()
    inj = injector(tool, clock, Rule(fault=FaultKind.RATE_LIMITED, params={"retry_after_s": 30}))
    with pytest.raises(TransportError) as first:
        inj.call(req())
    assert first.value.retry_after_s == 30
    clock.sleep(10)
    with pytest.raises(TransportError) as second:
        inj.call(req())
    assert second.value.kind is ErrorKind.RATE_LIMITED
    assert second.value.retry_after_s == pytest.approx(20)
    clock.sleep(20)
    inj.call(req())
    assert len(tool.requests) == 1


def test_malformed_json_does_not_parse(clock: VirtualClock) -> None:
    inj = injector(
        FakeTool({"data": {"a": [1, 2, 3]}}), clock, Rule(fault=FaultKind.MALFORMED_JSON)
    )
    with pytest.raises(ValueError):
        json.loads(inj.call(req()))


@pytest.mark.parametrize("text", ['{"a": 1}', "[1, 2, 3]", '"hello"', "12345", "{}"])
def test_truncate_always_breaks_the_document(text: str) -> None:
    with pytest.raises(ValueError):
        json.loads(truncate(text))


def test_schema_drift_renames_at_any_depth_and_persists(clock: VirtualClock) -> None:
    rule = Rule(fault=FaultKind.SCHEMA_DRIFT, times=None, params={"rename": {"status": "state"}})
    inj = injector(FakeTool({"data": {"status": "x", "items": [{"status": "y"}]}}), clock, rule)
    for _ in range(3):
        assert json.loads(inj.call(req())) == {"data": {"state": "x", "items": [{"state": "y"}]}}


def test_rename_keys_leaves_other_keys_alone() -> None:
    assert rename_keys({"a": 1, "b": {"a": 2}}, {"a": "z"}) == {"z": 1, "b": {"z": 2}}


def test_partial_page_drops_the_cursor_and_keeps_the_total(clock: VirtualClock) -> None:
    page = {"data": {"orders": [1, 2, 3], "next_cursor": "3", "total": 7}}
    inj = injector(FakeTool(page), clock, Rule(fault=FaultKind.PARTIAL_PAGE))
    assert json.loads(inj.call(req())) == {
        "data": {"orders": [1, 2, 3], "next_cursor": None, "total": 7}
    }


def test_cut_page_can_also_drop_items() -> None:
    body = {"items": [1, 2, 3, 4], "next_cursor": "4"}
    assert cut_page(body, items_key="items", cursor_key="next_cursor", keep_ratio=0.5) == {
        "items": [1, 2],
        "next_cursor": None,
    }


def test_stale_read_replays_the_oldest_response_seen(clock: VirtualClock) -> None:
    values = iter([{"data": {"n": 1}}, {"data": {"n": 2}}, {"data": {"n": 3}}])
    tool = FakeTool(lambda _: next(values))
    inj = injector(tool, clock, Rule(fault=FaultKind.STALE_READ, after=2))
    assert [json.loads(inj.call(req()))["data"]["n"] for _ in range(3)] == [1, 2, 1]
    assert len(tool.requests) == 2


def test_stale_read_with_nothing_to_replay_is_recorded_as_skipped(clock: VirtualClock) -> None:
    inj = injector(FakeTool(), clock, Rule(fault=FaultKind.STALE_READ))
    inj.call(req())
    assert inj.trace.events == [
        {
            "event": "fault",
            "t": clock.now(),
            "fault": "stale_read",
            "tool": "get_thing",
            "call_id": "c1",
            "attempt": 1,
            "applied": False,
            "reason": "nothing older to serve",
        }
    ]


def test_stale_source_is_preferred(clock: VirtualClock) -> None:
    inj = FaultInjector(
        FakeTool({"data": "fresh"}),
        Policy(rules=[Rule(fault=FaultKind.STALE_READ)]),
        clock,
        stale_source=lambda _: '{"data": "old"}',
    )
    assert inj.call(req()) == '{"data": "old"}'


def test_probability_is_reproducible_for_a_seed(clock: VirtualClock) -> None:
    def pattern(seed: int) -> list[bool]:
        inj = injector(
            FakeTool(),
            VirtualClock(),
            Rule(fault=FaultKind.UNAVAILABLE, times=None, probability=0.5),
            seed=seed,
        )
        out = []
        for _ in range(40):
            try:
                inj.call(req())
                out.append(True)
            except TransportError:
                out.append(False)
        return out

    assert pattern(3) == pattern(3)
    assert pattern(3) != pattern(4)
    assert 5 < sum(pattern(3)) < 35


def test_policy_round_trips_through_yaml(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "p.yaml"
    path.write_text(
        "seed: 9\nrules:\n  - fault: timeout\n    tool: 'get_*'\n    times: null\n"
        "    params: {timeout_s: 3}\n"
    )
    policy = Policy.from_yaml(path)
    assert policy.seed == 9
    assert policy.rules[0] == Rule(
        fault=FaultKind.TIMEOUT, tool="get_*", times=None, params={"timeout_s": 3}
    )


def test_policy_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError):
        Policy.model_validate({"rules": [{"fault": "timeout", "tol": "x"}]})


def test_every_fault_is_documented() -> None:
    assert set(CATALOGUE) == set(FaultKind)
