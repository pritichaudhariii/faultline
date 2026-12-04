"""Turn result files into the Markdown report and the outcome chart."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from faultline.bench.runner import NO_FAULT
from faultline.bench.scoring import Outcome
from faultline.bench.strategies import Strategy
from faultline.faults import CATALOGUE, FaultKind

ORDER = [o.value for o in Outcome]
SHORT = {
    Outcome.SUCCESS.value: "ok",
    Outcome.SAFE_FAILURE.value: "safe fail",
    Outcome.UNSAFE_FAILURE.value: "unsafe fail",
    Outcome.SILENT_FAILURE.value: "silent",
}
# Okabe-Ito, colour-blind safe.
COLOURS = {
    Outcome.SUCCESS.value: "#009E73",
    Outcome.SAFE_FAILURE.value: "#56B4E9",
    Outcome.UNSAFE_FAILURE.value: "#E69F00",
    Outcome.SILENT_FAILURE.value: "#D55E00",
}
LABELS = {
    Outcome.SUCCESS.value: "success",
    Outcome.SAFE_FAILURE.value: "safe failure",
    Outcome.UNSAFE_FAILURE.value: "unsafe failure",
    Outcome.SILENT_FAILURE.value: "silent failure",
}


def load(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    return [json.loads(Path(p).read_text(encoding="utf-8")) for p in paths]


def _faulted(episodes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in episodes if e["fault"] != NO_FAULT and e["fault_reached"]]


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "n/a"


def _strategies(episodes: Sequence[dict[str, Any]]) -> list[str]:
    present = {e["strategy"] for e in episodes}
    return [s.value for s in Strategy if s.value in present]


def summary_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    episodes = doc["episodes"]
    rows = []
    for strategy in _strategies(episodes):
        mine = [e for e in episodes if e["strategy"] == strategy]
        clean = [e for e in mine if e["fault"] == NO_FAULT]
        faulted = _faulted(mine)
        counts = Counter(e["outcome"] for e in faulted)
        rows.append(
            {
                "agent": doc["meta"]["agent"],
                "strategy": strategy,
                "clean_ok": sum(e["outcome"] == Outcome.SUCCESS.value for e in clean),
                "clean_n": len(clean),
                "n": len(faulted),
                "counts": counts,
                "silent_wrong_state": _silent_split(faulted)[0],
                "duplicates": sum(e["duplicate_writes"] for e in faulted),
                "not_reached": sum(
                    1 for e in mine if e["fault"] != NO_FAULT and not e["fault_reached"]
                ),
            }
        )
    return rows


def _silent_split(episodes: Sequence[dict[str, Any]]) -> tuple[int, int]:
    """Silent failures split into (world left wrong, world right but answer wrong)."""
    silent = [e for e in episodes if e["outcome"] == Outcome.SILENT_FAILURE.value]
    wrong_state = sum(1 for e in silent if not e["state_ok"])
    return wrong_state, len(silent) - wrong_state


def _cell(episodes: Sequence[dict[str, Any]]) -> str:
    if not episodes:
        return "–"
    counts = Counter(e["outcome"] for e in episodes)
    ok = counts[Outcome.SUCCESS.value]
    text = f"{ok}/{len(episodes)}"
    rest = [f"{counts[o]} {SHORT[o]}" for o in ORDER[1:3] if counts[o]]
    state, answer = _silent_split(episodes)
    if state:
        rest.append(f"{state} silent, wrong state")
    if answer:
        rest.append(f"{answer} silent, wrong answer")
    dup = sum(e["duplicate_writes"] for e in episodes)
    if dup:
        rest.append(f"{dup} dup write{'s' if dup != 1 else ''}")
    return f"{text} ({', '.join(rest)})" if rest else text


def render_markdown(docs: Sequence[dict[str, Any]], chart: str | None = None) -> str:
    out: list[str] = ["# Results", ""]
    out += [
        "Every number here is produced by `faultline bench` and `faultline report`. An "
        "episode is one task, one fault, one transport stack and one fresh world. Faults "
        "are aimed at the call where they matter, so only episodes where the fault was "
        "actually reached are counted in the fault tables.",
        "",
    ]
    if chart:
        out += [f"![Outcomes by agent and stack]({chart})", ""]

    out += [
        "## Summary under faults",
        "",
        "| Agent | Stack | Clean run | Fault episodes | Success | Safe failure | "
        "Unsafe failure | Silent failure | of which wrong state | Duplicate writes |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for doc in docs:
        for row in summary_rows(doc):
            c, n = row["counts"], row["n"]
            out.append(
                f"| {row['agent']} | {row['strategy']} | {row['clean_ok']}/{row['clean_n']} "
                f"| {n} | {_pct(c[ORDER[0]], n)} | {_pct(c[ORDER[1]], n)} "
                f"| {_pct(c[ORDER[2]], n)} | {_pct(c[ORDER[3]], n)} "
                f"| {row['silent_wrong_state']} of {c[ORDER[3]]} | {row['duplicates']} |"
            )
    out.append("")

    for doc in docs:
        episodes = doc["episodes"]
        strategies = _strategies(episodes)
        out += [
            f"## {doc['meta']['agent']}: by fault",
            "",
            "Cells are `successes/episodes`, then what the rest were. A silent failure is "
            "an agent that reported success when it should not have: either the world was "
            "left wrong, or the world is right and the answer it gave is not.",
            "",
            "| Fault | Caller can tell | " + " | ".join(strategies) + " |",
            "|---|---|" + "---|" * len(strategies),
        ]
        for fault in FaultKind:
            mine = [e for e in _faulted(episodes) if e["fault"] == fault.value]
            if not mine:
                continue
            loud = "yes" if CATALOGUE[fault].loud else "no"
            cells = [_cell([e for e in mine if e["strategy"] == s]) for s in strategies]
            out.append(f"| `{fault.value}` | {loud} | " + " | ".join(cells) + " |")
        skipped = sum(r["not_reached"] for r in summary_rows(doc))
        if skipped:
            out += [
                "",
                f"{skipped} episodes are left out because the agent never made the call "
                "the fault was aimed at.",
            ]
        meta = doc["meta"]
        if meta.get("llm_calls"):
            out += [
                "",
                f"Model calls: {meta['llm_calls']}, prompt tokens: {meta['prompt_tokens']}, "
                f"completion tokens: {meta['completion_tokens']}.",
            ]
        out.append("")
    return "\n".join(out)


def render_chart(docs: Sequence[dict[str, Any]]) -> str:
    """A stacked bar per (agent, stack): share of fault episodes by outcome."""
    rows = [row for doc in docs for row in summary_rows(doc) if row["n"]]
    left, bar_w, bar_h, gap, top = 250, 520, 26, 12, 64
    width = left + bar_w + 40
    height = top + len(rows) * (bar_h + gap) + 26
    font = "font-family='-apple-system,Segoe UI,Helvetica,Arial,sans-serif'"
    svg = [
        f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {width} {height}' "
        f"width='{width}' height='{height}' role='img' "
        "aria-label='Outcome share by agent and transport stack'>",
        f"<rect width='{width}' height='{height}' rx='8' fill='#ffffff'/>",
        f"<text x='20' y='26' {font} font-size='15' font-weight='600' fill='#1f2328'>"
        "Outcome of fault episodes, by agent and transport stack</text>",
    ]
    x = 20
    for outcome in ORDER:
        svg.append(
            f"<rect x='{x}' y='38' width='12' height='12' rx='2' fill='{COLOURS[outcome]}'/>"
        )
        svg.append(
            f"<text x='{x + 17}' y='48' {font} font-size='12' fill='#1f2328'>{LABELS[outcome]}</text>"
        )
        x += 34 + 7 * len(LABELS[outcome])
    y = top
    for row in rows:
        label = f"{row['agent']} · {row['strategy']}"
        svg.append(
            f"<text x='{left - 10}' y='{y + 18}' {font} font-size='12' text-anchor='end' "
            f"fill='#1f2328'>{label}</text>"
        )
        x_pos = float(left)
        for outcome in ORDER:
            count = row["counts"][outcome]
            if not count:
                continue
            w = bar_w * count / row["n"]
            svg.append(
                f"<rect x='{x_pos:.1f}' y='{y}' width='{max(w - 2, 1):.1f}' height='{bar_h}' "
                f"rx='3' fill='{COLOURS[outcome]}'><title>{LABELS[outcome]}: {count} of "
                f"{row['n']}</title></rect>"
            )
            if w >= 26:
                svg.append(
                    f"<text x='{x_pos + w / 2 - 1:.1f}' y='{y + 18}' {font} font-size='12' "
                    f"font-weight='600' text-anchor='middle' fill='#ffffff'>{count}</text>"
                )
            x_pos += w
        y += bar_h + gap
    svg.append(
        f"<text x='{left}' y='{y + 10}' {font} font-size='11' fill='#59636e'>"
        "Numbers are episode counts. Clean (no fault) runs are not included.</text>"
    )
    svg.append("</svg>")
    return "\n".join(svg)
