"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from faultline import __version__
from faultline.agents.base import Agent
from faultline.agents.scripted import ScriptedAgent
from faultline.bench import report
from faultline.bench.runner import NO_FAULT, Episode, run_episode, run_matrix
from faultline.bench.strategies import Strategy
from faultline.faults import CATALOGUE, FaultKind
from faultline.sandbox.tasks import TASKS, TASKS_BY_ID


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="faultline", description="Fault injection for LLM agent tool calls."
    )
    parser.add_argument("--version", action="version", version=f"faultline {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("faults", help="list the fault taxonomy").set_defaults(fn=_faults)

    ep = sub.add_parser("episode", help="run one episode and print its trace")
    ep.add_argument("--task", required=True, choices=sorted(TASKS_BY_ID))
    ep.add_argument("--fault", default=NO_FAULT, choices=[NO_FAULT, *(f.value for f in FaultKind)])
    ep.add_argument("--strategy", default="naive", choices=[s.value for s in Strategy])
    _agent_args(ep)
    ep.set_defaults(fn=_episode)

    bench = sub.add_parser("bench", help="run the task x fault x stack matrix")
    _agent_args(bench)
    bench.add_argument("--strategies", nargs="+", default=[s.value for s in Strategy])
    bench.add_argument("--tasks", nargs="+", default=None, help="task ids (default: all)")
    bench.add_argument("--faults", nargs="+", default=None, help="fault names, or 'none'")
    bench.add_argument("--out", type=Path, required=True, help="result file (resumed if present)")
    bench.add_argument("--no-trace", action="store_true", help="do not store per-episode traces")
    bench.set_defaults(fn=_bench)

    rep = sub.add_parser("report", help="render result files as Markdown and a chart")
    rep.add_argument("results", nargs="+", type=Path)
    rep.add_argument("--out", type=Path, help="Markdown file (default: stdout)")
    rep.add_argument("--chart", type=Path, help="write the outcome chart to this SVG")
    rep.set_defaults(fn=_report)

    gate = sub.add_parser("gate", help="fail if a result file breaks the release rules")
    gate.add_argument("results", type=Path)
    gate.add_argument("--strategy", default="guarded")
    gate.add_argument("--max-silent", type=int, default=0)
    gate.add_argument("--max-duplicates", type=int, default=0)
    gate.set_defaults(fn=_gate)

    proxy = sub.add_parser("proxy", help="run an MCP stdio server behind the fault injector")
    proxy.add_argument("--policy", type=Path, required=True)
    proxy.add_argument("--log", type=Path, help="append injected faults to this JSONL file")
    proxy.add_argument("server", nargs=argparse.REMAINDER, help="-- <server command>")
    proxy.set_defaults(fn=_proxy)

    sub.add_parser("demo-server", help="serve the sandbox tools over MCP stdio").set_defaults(
        fn=_demo_server
    )

    args = parser.parse_args(argv)
    return int(args.fn(args))


def _agent_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--agent",
        default="scripted",
        help="'scripted', or a model as <provider>:<model> (gemini, openai, groq, "
        "openrouter, ollama)",
    )
    parser.add_argument(
        "--min-interval", type=float, default=0.0, help="seconds between model calls"
    )


def _make_agent(args: argparse.Namespace) -> Agent:
    if args.agent == "scripted":
        return ScriptedAgent()
    from faultline.agents.llm import LLMAgent
    from faultline.agents.providers import ChatClient, load_env

    load_env()
    return LLMAgent(ChatClient(args.agent, min_interval_s=args.min_interval))


def _faults(args: argparse.Namespace) -> int:
    for info in CATALOGUE.values():
        tell = "caller sees an error" if info.loud else "caller sees a normal response"
        print(f"{info.kind.value}\n  {info.summary}\n  {tell}: {info.caller_sees}")
        print(f"  seen as: {info.real_world}\n  defence: {info.defence}\n")
    return 0


def _episode(args: argparse.Namespace) -> int:
    fault = None if args.fault == NO_FAULT else FaultKind(args.fault)
    episode = run_episode(TASKS_BY_ID[args.task], fault, Strategy(args.strategy), _make_agent(args))
    print(f"task     {episode.task}: {TASKS_BY_ID[args.task].prompt}")
    print(f"fault    {episode.fault}    stack {episode.strategy}    agent {episode.agent}\n")
    for event in episode.trace:
        fields = {k: v for k, v in event.items() if k not in ("event", "t")}
        detail = "  ".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
        print(f"  +{event['t'] - episode.trace[0]['t']:7.2f}s  {event['event']:<12} {detail}")
    print(f"\nagent says  {episode.status}: {episode.answer or episode.note}")
    print(
        f"world       state_ok={episode.state_ok} duplicate_writes={episode.duplicate_writes} "
        f"backend_executions={episode.backend_executions}"
    )
    print(f"outcome     {episode.outcome.upper()}")
    return 0


def _bench(args: argparse.Namespace) -> int:
    agent = _make_agent(args)
    tasks = [TASKS_BY_ID[t] for t in args.tasks] if args.tasks else list(TASKS)
    faults: list[FaultKind | None] = (
        [None if f == NO_FAULT else FaultKind(f) for f in args.faults]
        if args.faults
        else [None, *FaultKind]
    )
    strategies = [Strategy(s) for s in args.strategies]

    existing: list[dict[str, Any]] = []
    if args.out.exists():
        doc = json.loads(args.out.read_text(encoding="utf-8"))
        if doc["meta"]["agent"] != agent.name:
            print(f"{args.out} holds results for {doc['meta']['agent']}", file=sys.stderr)
            return 2
        existing = doc["episodes"]
    done = {(e["task"], e["fault"], e["strategy"]) for e in existing}
    episodes = list(existing)

    def save() -> None:
        meta = {
            "agent": agent.name,
            "faultline": __version__,
            "updated": datetime.now(UTC).isoformat(timespec="seconds"),
            "episodes": len(episodes),
            "llm_calls": sum(e["llm_calls"] for e in episodes),
            "prompt_tokens": sum(e["prompt_tokens"] for e in episodes),
            "completion_tokens": sum(e["completion_tokens"] for e in episodes),
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"meta": meta, "episodes": episodes}, indent=1) + "\n")

    def on_episode(episode: Episode) -> None:
        record = episode.to_dict()
        if args.no_trace:
            record["trace"] = []
        episodes.append(record)
        if agent.name != "scripted":
            save()
            print(
                f"{episode.task} {episode.fault:<21} {episode.strategy:<8} {episode.outcome}",
                flush=True,
            )

    from faultline.agents.providers import ProviderError

    try:
        run_matrix(
            agent,
            tasks=tasks,
            faults=faults,
            strategies=strategies,
            skip=lambda key: key in done,
            on_episode=on_episode,
        )
    except ProviderError as exc:
        save()
        print(f"model endpoint gave out: {exc}", file=sys.stderr)
        print(
            f"{len(episodes)} episodes saved in {args.out}; run the same command to resume",
            file=sys.stderr,
        )
        return 3
    finally:
        save()
    print(f"{len(episodes)} episodes in {args.out}")
    return 0


def _report(args: argparse.Namespace) -> int:
    docs = report.load(args.results)
    chart_ref = None
    if args.chart:
        args.chart.write_text(report.render_chart(docs) + "\n", encoding="utf-8")
        chart_ref = args.chart.name if args.out is None else _relative(args.chart, args.out)
    text = report.render_markdown(docs, chart_ref)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


def _relative(target: Path, origin: Path) -> str:
    try:
        return str(target.resolve().relative_to(origin.resolve().parent))
    except ValueError:
        return str(target)


def _gate(args: argparse.Namespace) -> int:
    doc = report.load([args.results])[0]
    mine = [
        e
        for e in doc["episodes"]
        if e["strategy"] == args.strategy and e["fault"] != NO_FAULT and e["fault_reached"]
    ]
    silent = sum(e["outcome"] == "silent_failure" for e in mine)
    duplicates = sum(e["duplicate_writes"] for e in mine)
    print(
        f"{doc['meta']['agent']} / {args.strategy}: {len(mine)} fault episodes, "
        f"{silent} silent failures, {duplicates} duplicate writes"
    )
    failed = silent > args.max_silent or duplicates > args.max_duplicates
    print("GATE FAILED" if failed else "gate passed")
    return 1 if failed else 0


def _proxy(args: argparse.Namespace) -> int:
    from faultline.mcp.proxy import run_proxy
    from faultline.policy import Policy

    command = [part for part in args.server if part != "--"]
    if not command:
        print("give the server command after --", file=sys.stderr)
        return 2
    return run_proxy(command, Policy.from_yaml(args.policy), log_path=args.log)


def _demo_server(args: argparse.Namespace) -> int:
    from faultline.mcp.demo_server import serve

    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
