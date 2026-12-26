"""Step 2b: the Logic Compiler. Builds the Z3 formula for one command and solves it.

It runs only inside the sandboxed worker (worker.py), so a solver hang or crash can't take the
caller down. The formula is built from data (request.request_for), never from generated code.

The question Z3 is asked:

    Facts(S0) and T(S0, A, S1) and not I(S1)      satisfiable?

    Facts(S0)  what the snapshot says before the command. A missing fact is left open,
               so Z3 may pick the value that breaks a rule (fail-safe).
    T          what command A leaves: the facts whose name ends in _after or _during.
    I          the rules (built_in_rules.toml and the user's own), one copy for each object they
               are about.

    sat      some end state breaks a rule; Z3's model is the counterexample    -> BLOCK
    unsat    no end state breaks an encoded rule                               -> APPROVE
    unknown  undecided                                                         -> BLOCK

I(S0) is not assumed (decided 18/12). During an incident the cluster often already breaks a rule;
assuming I(S0) would then make every command look safe. Rules already broken before the command
are reported separately. Facts and T are checked for consistency first: if they contradict each
other, the main check is unsat for the wrong reason, so that case is an error (BLOCK).

This file knows no rule by name. A rule is a tree of its condition (condition.py), e.g.
    ["or", [">=", "ready_during", "minimum"], [">=", "ready_during", "ready_before"]]
"""

import time
from typing import Any

import z3

INT32_MAX = 2**31 - 1  # Kubernetes stores replica counts as 32-bit integers


class EncodingError(ValueError):
    """The request can't be turned into a formula (malformed facts)."""


def solve(request: dict[str, Any]) -> dict[str, Any]:
    """Build the formula for one request and solve it. Returns a JSON-serialisable result.

    request = {"cases": [{"object": "Deployment hr/geo", "for_each": "workload",
                          "facts": {"replicas_before": 3, ...}, "notes": {...},
                          "created": True if the command creates the object}, ...],
               "rules": [{"name": "I1", "for_each": "workload", "must_hold": [...],
                          "already_broken": [...] or None}, ...],
               "timeout_ms": int}          (the shape request.request_for returns)
    """
    timeout_ms = _fact(request.get("timeout_ms", 5000), "timeout_ms")
    parts = {"facts": [], "change": [], "rules": {}, "broken_before": {}, "shown": {}, "missing": []}
    for case in request["cases"]:
        variables = _add_facts(case, parts)
        for rule in request["rules"]:
            if rule["for_each"] == case["for_each"]:
                _add_rule(rule, case, variables, parts)

    formula = _formula(parts)
    checked = list(parts["rules"])
    started = time.perf_counter()
    answer, model, error = _check(parts, timeout_ms)
    if error is not None:
        return _result(None, started, parts, checked, error=error, formula=formula)
    already_broken = _already_broken(parts, timeout_ms)
    counterexample = None
    if answer == z3.sat:
        counterexample = _broken_rules(parts, model, timeout_ms)
    return _result(str(answer), started, parts, checked, counterexample, already_broken, formula=formula)


# ---- the facts and the rules ----


def _add_facts(case: dict[str, Any], parts: dict[str, Any]) -> dict[str, z3.ExprRef]:
    """Make one Z3 variable for each fact of one object, and pin it to the fact's answer."""
    variables = {}
    for name, answer in case["facts"].items():
        full_name = case["object"] + ": " + name
        about_after = name.endswith("_after") or name.endswith("_during")
        pins = parts["facts"]
        if about_after:
            pins = parts["change"]

        if isinstance(answer, bool):
            variables[name] = z3.Bool(full_name)
            pins.append(variables[name] == answer)
            continue
        number = z3.Int(full_name)
        variables[name] = number
        # The snapshot's numbers are within Kubernetes' range. A number the command leaves may be any
        # integer, so that a rule can catch a bad one.
        if not about_after:
            pins.append(number >= 0)
            pins.append(number <= INT32_MAX)
        if answer is None:
            parts["missing"].append(full_name)  # left open: Z3 may take the worst value
        elif isinstance(answer, dict):
            pins.append(number >= _whole_number(answer["from"], name))
            pins.append(number <= _whole_number(answer["to"], name))
        elif about_after:
            pins.append(number == _whole_number(answer, name))
        else:
            pins.append(number == _fact(answer, name))
    return variables


def _add_rule(rule: dict[str, Any], case: dict[str, Any], variables: dict, parts: dict[str, Any]) -> None:
    """Add one rule for one object, named e.g. "I1 Deployment hr/geo"."""
    name = rule["name"] + " " + case["object"]
    parts["rules"][name] = _condition(rule["must_hold"], variables)
    if rule["already_broken"] is not None and not case.get("created"):
        parts["broken_before"][name] = _condition(rule["already_broken"], variables)
    # A counterexample shows the facts the rule uses, and the notes that explain them.
    used = _facts_in(rule["must_hold"])
    shown = {}
    for fact, variable in variables.items():
        if fact in used:
            shown[fact.replace("_", " ")] = variable
    for note, text in case["notes"].items():
        shown[note.replace("_", " ")] = text
    parts["shown"][name] = shown


def _facts_in(tree: Any) -> list[str]:
    """The fact names in a condition's tree."""
    if isinstance(tree, int):
        return []
    if isinstance(tree, str):
        return [tree]
    names = []
    for part in tree[1:]:  # tree[0] is the word: and, or, not, >=, ...
        names.extend(_facts_in(part))
    return names


def _condition(tree: Any, variables: dict[str, z3.ExprRef]) -> Any:
    """A condition's tree -> its Z3 formula: a number, a fact's name, or [word, part, part, ...]."""
    if isinstance(tree, int):
        return tree
    if isinstance(tree, str):
        return variables[tree]
    word = tree[0]
    sides = []
    for part in tree[1:]:
        sides.append(_condition(part, variables))
    if word == "and":
        return z3.And(*sides)
    if word == "or":
        return z3.Or(*sides)
    if word == "not":
        return z3.Not(sides[0])
    if z3.is_bool(sides[0]) or z3.is_bool(sides[1]):
        raise EncodingError(f"only numbers can be compared: {tree!r}")
    if word == ">=":
        return sides[0] >= sides[1]
    if word == ">":
        return sides[0] > sides[1]
    if word == "<=":
        return sides[0] <= sides[1]
    if word == "<":
        return sides[0] < sides[1]
    if word == "==":
        return sides[0] == sides[1]
    if word == "!=":
        return sides[0] != sides[1]
    raise EncodingError(f"unknown word in a rule: {word!r}")


# ---- checking the values in the request ----


def _fact(value: Any, name: str) -> int:
    """A snapshot value: an integer within Kubernetes' range (0 to INT32_MAX)."""
    number = _whole_number(value, name)
    if not 0 <= number <= INT32_MAX:
        raise EncodingError(f"{name} is outside the Kubernetes int32 range: {number}")
    return number


def _whole_number(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EncodingError(f"{name} must be an integer, got {value!r}")
    return value


# ---- solving ----


def _check(
    parts: dict[str, Any], timeout_ms: int
) -> tuple[z3.CheckSatResult | None, z3.ModelRef | None, str | None]:
    """Run the two Z3 checks: are Facts and T consistent, then is Facts and T and not I satisfiable?

    Returns (Z3's answer, the model if sat, an error message or None).
    """
    # 1. Facts and T must be consistent; otherwise check 2 would be unsat for no real reason.
    consistency = z3.Solver()
    consistency.set("timeout", timeout_ms)
    consistency.add(*parts["facts"], *parts["change"])
    consistent = consistency.check()
    if consistent != z3.sat:
        return None, None, f"facts and change are inconsistent (z3: {consistent}); refusing to approve"

    # 2. The negated safety property. With no rules (the command touches nothing), I is true.
    rules = list(parts["rules"].values())
    every_rule = z3.BoolVal(True)
    if rules:
        every_rule = z3.And(*rules)
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.add(*parts["facts"], *parts["change"])
    solver.add(z3.Not(every_rule))
    answer = solver.check()
    if answer == z3.sat:
        return answer, solver.model(), None
    return answer, None, None


def _already_broken(parts: dict[str, Any], timeout_ms: int) -> list[str]:
    """The rules that were surely broken before the command: reported, not assumed away. Surely means
    that no value of a missing fact makes the rule's already_broken condition false."""
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.add(*parts["facts"], *parts["change"])
    names = []
    for name, condition in parts["broken_before"].items():
        solver.push()
        solver.add(z3.Not(condition))
        if solver.check() == z3.unsat:
            names.append(name)
        solver.pop()
    return names


def _broken_rules(parts: dict[str, Any], model: z3.ModelRef, timeout_ms: int) -> dict[str, Any]:
    """Every rule the command can break: {rule name: the values of a counterexample to that rule}.

    `model` is the main check's counterexample: one end state, which breaks at least one rule. Another
    rule may break only in another end state (e.g. a rollout that stops a different pod), so each rule
    that holds in `model` is asked about on its own. This adds names; the decision is already BLOCK.
    """
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.add(*parts["facts"], *parts["change"])
    counterexample = {}
    for name, rule in parts["rules"].items():
        if z3.is_false(model.eval(rule, model_completion=True)):
            counterexample[name] = _values(model, parts["shown"][name])
            continue
        solver.push()
        solver.add(z3.Not(rule))
        if solver.check() == z3.sat:
            counterexample[name] = _values(solver.model(), parts["shown"][name])
        solver.pop()
    return counterexample


def _values(model: z3.ModelRef, shown: dict[str, Any]) -> dict[str, Any]:
    """The values behind one rule, read from Z3's model as plain numbers and true/false."""
    values = {}
    for label, value in shown.items():
        values[label] = _plain(model, value)
    return values


def _plain(model: z3.ModelRef, value: Any) -> Any:
    """A Z3 expression's value in the model as an int or a bool; anything else as it is."""
    if not isinstance(value, z3.ExprRef):
        return value
    evaluated = model.eval(value, model_completion=True)
    if z3.is_int_value(evaluated):
        return evaluated.as_long()
    return z3.is_true(evaluated)


def _formula(parts: dict[str, Any]) -> dict[str, Any]:
    """What Z3 is asked, as readable text: the facts, the change and each rule."""
    rules = {}
    for name, rule in parts["rules"].items():
        rules[name] = _one_line(rule)
    facts = []
    for fact in parts["facts"]:
        facts.append(_one_line(fact))
    change = []
    for step in parts["change"]:
        change.append(_one_line(step))
    return {"facts": facts, "change": change, "rules": rules}


def _one_line(expression: z3.ExprRef) -> str:
    """Z3's text for an expression, without the line breaks it adds to long ones."""
    return " ".join(str(expression).split())


def _result(
    z3_result: str | None,
    started: float,
    parts: dict[str, Any],
    checked: list[str],
    counterexample: dict[str, Any] | None = None,
    already_broken: list[str] | None = None,
    error: str | None = None,
    formula: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The result the worker sends back: Z3's raw answer, the rules checked and broken, the
    counterexample, rules already broken before the command, missing facts, solver time, any error
    and the formula as text."""
    return {
        "z3_result": z3_result,
        "checked_invariants": checked,
        "violated_invariants": list(counterexample or {}),
        "counterexample": counterexample,
        "pre_state_violations": already_broken or [],
        "missing_facts": parts["missing"],
        "solver_ms": (time.perf_counter() - started) * 1000.0,
        "error": error,
        "formula": formula,
    }
