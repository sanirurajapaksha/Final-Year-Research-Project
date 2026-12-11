"""Step 3: the Logic Compiler. Builds the Z3 formula for one command and solves it.

It runs only inside the sandboxed worker (worker.py), so a solver hang or crash can't take the
caller down. The formula is built from data, never from generated code.

The question Z3 is asked:

    Facts(S0) and T(S0, A, S1) and not I(S1)      satisfiable?

    Facts(S0)  what the cluster state says before the command. A missing fact is left open,
               so Z3 may pick the value that breaks a rule (fail-safe).
    T          what command A changes, from state S0 to state S1.
    I          the rules (invariants) that must hold afterwards.

    sat      some end state breaks a rule; Z3's model is the counterexample    -> BLOCK
    unsat    no end state breaks an encoded rule                               -> APPROVE
    unknown  undecided                                                         -> BLOCK

I(S0) is not assumed. During an incident the cluster often already breaks a rule; assuming I(S0)
would then make every command look safe. Rules already broken before the command are reported
separately. Facts and T are checked for consistency first: if they contradict each other, the main
check is unsat for the wrong reason, so that case is an error (BLOCK), never an APPROVE.

To do: build the formula for each command from shared parts, not one function per command type.
"""

from typing import Any

import z3

INT32_MAX = 2**31 - 1  # Kubernetes stores replica counts as 32-bit integers


class EncodingError(ValueError):
    """The request can't be turned into a formula (unsupported change or malformed facts)."""


def solve(request: dict[str, Any]) -> dict[str, Any]:
    """Build the formula for one request and solve it. Returns a JSON-serialisable result.

    request = {"action": {...}, "facts": {...}, "timeout_ms": int}
    """
    raise NotImplementedError


def _in_protected_namespace(action: dict[str, Any]) -> bool:
    """Fact for I2: does the command touch a protected namespace (policy.py)?"""
    raise NotImplementedError


def _fact(facts: dict[str, Any], key: str) -> int | None:
    """An integer fact, checked to be within Kubernetes' range (0 to INT32_MAX); None if missing."""
    raise NotImplementedError


def _bool_fact(facts: dict[str, Any], key: str) -> bool | None:
    """A true/false fact; None if missing."""
    raise NotImplementedError


def _pods_fact(facts: dict[str, Any], key: str, replicas: int | None, round_up: bool) -> int | None:
    """A rolling-update limit (max_unavailable or max_surge) as a number of pods, or None if unknown.

    A percentage is a percentage of the replicas. Kubernetes rounds maxUnavailable down and
    maxSurge up (Deployment docs; ResolveFenceposts in the deployment controller).
    """
    raise NotImplementedError


def _check(
    state_facts: list, transition: list, invariants_after: dict[str, z3.BoolRef], timeout_ms: int
) -> tuple[z3.CheckSatResult | None, z3.ModelRef | None, str | None]:
    """Run the two Z3 checks: are Facts and T consistent, then is Facts and T and not I satisfiable?

    Returns (Z3's answer, the model if sat, an error message or None).
    """
    raise NotImplementedError


def _violated(model: z3.ModelRef, invariants_after: dict[str, z3.BoolRef]) -> list[str]:
    """Names of the rules that are false in the counterexample."""
    raise NotImplementedError


def _formula(state_facts: list, transition: list, invariants: dict[str, z3.BoolRef]) -> dict[str, Any]:
    """What Z3 is asked, as readable text: the facts, the change and each rule."""
    raise NotImplementedError


def _one_line(expression: z3.ExprRef) -> str:
    """Z3's text for an expression, without the line breaks it adds to long ones."""
    raise NotImplementedError


def _result(
    z3_result: str | None,
    started: float,
    missing: list[str],
    checked: list[str],
    violated: list[str] | None = None,
    counterexample: dict[str, Any] | None = None,
    pre_state_violations: list[str] | None = None,
    error: str | None = None,
    formula: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The result the worker sends back: Z3's raw answer, the rules checked and broken, the
    counterexample, rules already broken before the command, missing facts, solver time, any error
    and the formula as text."""
    raise NotImplementedError
