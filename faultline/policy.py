"""Fault policies: which fault hits which call.

A policy is an ordered list of rules. A rule names a fault, a tool pattern and a
window over the calls that match the pattern (``after`` skipped, then ``times``
affected). Windows are counted in calls, not wall time, so the same policy produces
the same faults on every run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from faultline.faults import FaultKind


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fault: FaultKind
    tool: str = Field(default="*", description="fnmatch pattern over tool names")
    after: int = Field(default=0, ge=0, description="matching calls to let through first")
    times: int | None = Field(
        default=1, ge=1, description="matching calls to affect; null means every call"
    )
    probability: float = Field(default=1.0, ge=0.0, le=1.0)
    params: dict[str, Any] = Field(default_factory=dict)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed: int = 0
    rules: list[Rule] = Field(default_factory=list)

    @classmethod
    def from_yaml(cls, path: str | Path) -> Policy:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.model_validate(raw)

    @classmethod
    def none(cls) -> Policy:
        return cls()
