"""M3's output: the safety gate's answer for one write command (M3 -> M4, and M3 -> M2 on BLOCK)."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Z3Result(StrEnum):
    """Z3's raw answer on the NEGATED safety formula.

    `sat` means Z3 found a counterexample (the command is unsafe in the encoded model);
    `unsat` means no counterexample exists in the encoded model.
    """

    SAT = "sat"
    UNSAT = "unsat"
    UNKNOWN = "unknown"


class GateDecision(StrEnum):
    APPROVE = "APPROVE"
    BLOCK = "BLOCK"


class SafetyVerdict(BaseModel):
    """The raw solver result and the gate decision are separate fields on purpose."""

    command: str
    # None when M3 decided before reaching the solver (pre-filter rejection, timeout, error).
    z3_result: Z3Result | None = None
    decision: GateDecision
    reason: str
    violated_invariants: list[str] = []
    counterexample: dict[str, Any] | None = None
    # Milliseconds per stage: prefilter, extractor, formulation, solver.
    timings_ms: dict[str, float] = {}


class ClusterState(BaseModel):
    """Defined the state of the cluster. Used to get details about constraint regarding the cluster."""


class Verdict(BaseModel):
    """Safety gate's answer for one command."""

    command: str
    decision: str  # "APPROVE" or "BLOCK"
    # True: M3 couldn't finish its check, so it doesn't know. Blocked, unless a person allows it.
    needs_human: bool = False
    reason: str
    stage: str  # the step that decided: "prefilter", "effects", "facts" or "solver"
    z3_result: str | None = None  # "sat", "unsat" or "unknown"; None if Z3 wasn't reached
    violated_invariants: list[str] = Field(default_factory=list)
    counterexample: dict[str, Any] | None = None
    formula: dict[str, Any] | None = None  # what Z3 was asked, as text
    # What the command would change, one entry per object; Secret values are hidden.
    effects: list[dict[str, Any]] = Field(default_factory=list)
    timings_ms: dict[str, float] = Field(default_factory=dict)  # milliseconds per step
