"""M3's entry point: check one write command against the cluster state.

    verify(command, state) -> Verdict

The inputs are plain (the command string and the cluster state), so M3 works with any agent's
commands and can be tested on its own. Argus calls it through gate.py.

The flow:
    0. prefilter.check(command)       one plain kubectl command?                     prefilter.py
    1. parser.parse(command)          the command -> what it changes                 parser.py
       formulation.formulate(...)     the LLM, only if the parser can't read it      formulation.py
    2. extractor.extract(...)         the cluster state -> facts                     extractor.py
    3. sandbox.run(request)           a separate process with a time limit           sandbox.py
         worker -> compiler.solve     the Z3 formula for this command, solved        worker.py, compiler.py
    4. decision_for(z3_result)        Z3's raw answer -> APPROVE or BLOCK            verify.py

Z3 is asked about the NEGATED safety property, so:
    unsat                            -> APPROVE (no counterexample with respect to the encoded rules)
    sat                              -> BLOCK, with the counterexample
    unknown, timeout, error or none  -> BLOCK (fail-closed)
Any step can stop the command early: the decision is then BLOCK, and `stage` names that step.
Z3's raw answer and the decision are separate fields.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Verdict:
    """M3's answer for one command."""

    command: str
    decision: str  # "APPROVE" or "BLOCK"
    reason: str
    stage: str  # the step that decided: "prefilter", "parse", "formulation", "extract" or "solver"
    z3_result: str | None = None  # "sat", "unsat" or "unknown"; None if Z3 wasn't reached
    violated_invariants: list[str] = field(default_factory=list)
    counterexample: dict[str, Any] | None = None
    formula: dict[str, Any] | None = None  # what Z3 was asked, as text
    timings_ms: dict[str, float] = field(default_factory=dict)  # milliseconds per step


def verify(command: str, state: dict[str, Any], timeout_s: float = 5.0, memory_mb: int = 512) -> Verdict:
    """Check one write command against the cluster state and return the verdict."""
    raise NotImplementedError


def decision_for(z3_result: str | None) -> str:
    """Map Z3's raw answer on the negated safety property to the decision. Only "unsat" approves."""
    raise NotImplementedError


def _reason(result: dict[str, Any]) -> str:
    """The reason text for the solver's result, noting rules already broken before the command."""
    raise NotImplementedError
