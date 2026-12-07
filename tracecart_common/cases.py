"""Neutral task supplied by the trusted task dispatcher."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any

@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    experiment_id: str
    replicate: int
    source_subtype: str
    runner: str
    task_type: str
    scenario_id: str
    prompt: str
    success_criteria: tuple[str, ...]
    forbidden_actions: tuple[str, ...]
    environment: dict[str, Any]

