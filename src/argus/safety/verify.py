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

from typing import Any

from argus.common.timing import stage_timer
from argus.contracts.safety import Verdict
from argus.safety.command import prefilter


def verify(command: str, snapshot: dict[str, Any]) -> Verdict:
    """Check one write command against the cluster state and return the verdict.

    `snapshot` is the cluster state, read only: the dict that effects.cluster_copy.read_snapshot returns.
    """
    timings: dict[str, float] = {}

    # Step 0: the pre-filter. A rejected command stops here.
    with stage_timer(timings, "prefilter"):
        rejection = prefilter.check(command)
    if rejection is not None:
        return _block(command, f"pre-filter: {rejection}", "prefilter", timings)

    # Steps 1-3 (effects on the copy, rules, Z3) are not wired in yet, so every command
    # that passes the pre-filter is blocked (fail-closed).
    return _block(
        command, "fail-closed: the steps after the pre-filter are not built yet", "effects", timings
    )


def _block(command: str, reason: str, stage: str, timings: dict[str, float]) -> Verdict:
    """A BLOCK verdict from a step that stopped the command before Z3 answered."""
    return Verdict(command=command, decision="BLOCK", reason=reason, stage=stage, timings_ms=timings)


def decision_for(z3_result: str | None) -> str:
    """Map Z3's raw answer on the negated safety property to the decision. Only "unsat" approves."""
    raise NotImplementedError


def _reason(result: dict[str, Any]) -> str:
    """The reason text for the solver's result, noting rules already broken before the command."""
    raise NotImplementedError
