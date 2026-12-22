"""Step 2b: the Logic Compiler. Builds the Z3 formula for one command and solves it.

It runs only inside the sandboxed worker (worker.py), so a solver hang or crash can't take the
caller down. The formula is built from data (facts.request_for), never from generated code.

The question Z3 is asked:

    Facts(S0) and T(S0, A, S1) and not I(S1)      satisfiable?

    Facts(S0)  what the snapshot says before the command. A missing fact is left open,
               so Z3 may pick the value that breaks a rule (fail-safe).
    T          what command A changes, from the effects list.
    I          the rules, one copy for each object the command touches (I1-I5).

    sat      some end state breaks a rule; Z3's model is the counterexample    -> BLOCK
    unsat    no end state breaks an encoded rule                               -> APPROVE
    unknown  undecided                                                         -> BLOCK

I(S0) is not assumed (decided 18/12). During an incident the cluster often already breaks a rule;
assuming I(S0) would then make every command look safe. Rules already broken before the command
are reported separately. Facts and T are checked for consistency first: if they contradict each
other, the main check is unsat for the wrong reason, so that case is an error (BLOCK).

"Not worse" (decided 18/12): a counting rule (I1, I3, I5) also holds when the command leaves that
number no lower than before. So a partial repair of an already broken workload is approved, and
anything that makes it worse is blocked.

The rules, for a touched object o:
    I1  0 <= replicas_after <= 2^31-1  and
        (replicas_after >= min and replicas_after >= autoscaler_min  or  replicas_after >= replicas_before)
    I2  in_protected_namespace(o)  ->  not changed(o)
    I3  ready_during >= min  or  ready_during >= ready_before,
        where ready_during = ready_before - ready_deleted - pods_down,
        and pods_down is anything from 0 to max_unavailable during a rollout (0 otherwise)
    I4  used_by_a_running_pod(o)  ->  exists_after(o)
    I5  a Service still has a pod to send traffic to:
        (ready_after >= 1    or  ready_after >= ready_before)  and
        (running_after >= 1  or  running_after >= running_before)
"""

import time
from typing import Any

import z3

INT32_MAX = 2**31 - 1  # Kubernetes stores replica counts as 32-bit integers


class EncodingError(ValueError):
    """The request can't be turned into a formula (malformed facts)."""


def solve(request: dict[str, Any]) -> dict[str, Any]:
    """Build the formula for one request and solve it. Returns a JSON-serialisable result.

    request = {"touched": [...], "used": [...], "workloads": [...], "services": [...], "timeout_ms": int}
    (the shape facts.request_for returns).
    """
    timeout_ms = _fact(request.get("timeout_ms", 5000), "timeout_ms")
    parts = {"facts": [], "change": [], "rules": {}, "shown": {}, "missing": [], "already_broken": []}
    for item in request["touched"]:
        _protected_rule(item, parts)
    for item in request["used"]:
        _in_use_rule(item, parts)
    for item in request["workloads"]:
        _workload_rules(item, parts)
    for item in request["services"]:
        _service_rule(item, parts)

    formula = _formula(parts)
    checked = list(parts["rules"])
    started = time.perf_counter()
    answer, model, error = _check(parts, timeout_ms)
    if error is not None:
        return _result(None, started, parts, checked, error=error, formula=formula)
    if answer == z3.sat:
        counterexample = _broken_rules(parts, model, timeout_ms)
        return _result("sat", started, parts, checked, list(counterexample), counterexample, formula=formula)
    return _result(str(answer), started, parts, checked, formula=formula)


# ---- the rules: one function for each kind of rule, used for every object it covers ----


def _protected_rule(item: dict[str, Any], parts: dict[str, Any]) -> None:
    """I2 for one touched object: nothing in a protected namespace changes."""
    key = item["object"]
    protected = z3.Bool(key + ": in a protected namespace")
    changed = z3.Bool(key + ": changed")
    parts["facts"].append(protected == _bool_fact(item, "protected"))
    parts["change"].append(changed)  # the effects list says it is created, changed or deleted
    name = "I2 " + key
    parts["rules"][name] = z3.Implies(protected, z3.Not(changed))
    parts["shown"][name] = {"in a protected namespace": protected, "changed": changed}


def _in_use_rule(item: dict[str, Any], parts: dict[str, Any]) -> None:
    """I4 for one deleted ConfigMap, Secret, PVC, PersistentVolume or ServiceAccount: no running pod
    uses it."""
    key = item["object"]
    used_by = item["used_by"]
    if not isinstance(used_by, list):
        raise EncodingError(f"used_by of {key!r} must be a list, got {used_by!r}")
    in_use = z3.Bool(key + ": used by a running pod")
    exists_after = z3.Bool(key + ": exists after")
    parts["facts"].append(in_use == (len(used_by) > 0))
    parts["change"].append(z3.Not(exists_after))  # the command deletes it
    name = "I4 " + key
    parts["rules"][name] = z3.Implies(in_use, exists_after)
    parts["shown"][name] = {"used by a running pod": in_use, "exists after": exists_after, "used by": used_by}


def _workload_rules(item: dict[str, Any], parts: dict[str, Any]) -> None:
    """I1 and I3 for one touched workload."""
    key = item["object"]
    replicas_before = z3.Int(key + ": replicas_before")
    replicas_after = z3.Int(key + ": replicas_after")
    minimum = z3.Int(key + ": min_replicas")
    autoscaler_min = z3.Int(key + ": autoscaler_min")
    ready_before = z3.Int(key + ": ready_before")
    ready_deleted = z3.Int(key + ": ready_deleted")
    pods_down = z3.Int(key + ": pods_down")

    # Facts(S0): values from the snapshot, each within Kubernetes' range; a missing one stays free.
    _pin(parts, key, item, "replicas_before", replicas_before)
    _pin(parts, key, item, "min_replicas", minimum)
    _pin(parts, key, item, "autoscaler_min", autoscaler_min)
    _pin(parts, key, item, "ready_before", ready_before)
    _pin(parts, key, item, "ready_deleted", ready_deleted)

    # T: the new replica count (any integer, so I1's range check can catch a bad one; unknown -> free).
    after = item.get("replicas_after")
    if after is None:
        parts["missing"].append(key + ": replicas_after")
    else:
        parts["change"].append(replicas_after == _whole_number(after, "replicas_after"))
    # T: a rollout takes 0 to max_unavailable ready pods down at a time; otherwise none.
    if _bool_fact(item, "template_changed"):
        max_unavailable = z3.Int(key + ": max_unavailable")
        _pin(parts, key, item, "max_unavailable", max_unavailable)
        parts["change"].append(pods_down >= 0)
        parts["change"].append(pods_down <= max_unavailable)
        parts["change"].append(pods_down <= ready_before - ready_deleted)
    else:
        parts["change"].append(pods_down == 0)

    ready_during = ready_before - ready_deleted - pods_down
    in_range = z3.And(replicas_after >= 0, replicas_after <= INT32_MAX)
    i1 = "I1 " + key
    i3 = "I3 " + key
    enough = z3.And(replicas_after >= minimum, replicas_after >= autoscaler_min)
    parts["rules"][i1] = z3.And(in_range, z3.Or(enough, replicas_after >= replicas_before))
    parts["rules"][i3] = z3.Or(ready_during >= minimum, ready_during >= ready_before)
    parts["shown"][i1] = {
        "replicas before": replicas_before,
        "replicas after": replicas_after,
        "minimum": minimum,
        "minimum from": item.get("min_from", ""),
        "autoscaler minimum": autoscaler_min,
    }
    parts["shown"][i3] = {
        "ready pods before": ready_before,
        "ready pods deleted": ready_deleted,
        "pods down during the rollout": pods_down,
        "ready pods during": ready_during,
        "minimum": minimum,
        "minimum from": item.get("min_from", ""),
    }

    # Rules already broken before the command (reported, not assumed away).
    known_before = item.get("replicas_before")
    known_minimum = item.get("min_replicas")
    known_autoscaler_min = item.get("autoscaler_min")
    known_ready = item.get("ready_before")
    if known_before is not None:
        below_minimum = known_minimum is not None and known_before < known_minimum
        below_autoscaler = known_autoscaler_min is not None and known_before < known_autoscaler_min
        if below_minimum or below_autoscaler:
            parts["already_broken"].append(i1)
    if known_minimum is not None and known_ready is not None and known_ready < known_minimum:
        parts["already_broken"].append(i3)


def _service_rule(item: dict[str, Any], parts: dict[str, Any]) -> None:
    """I5 for one Service: it still selects a ready pod and a running pod, unless it had none."""
    key = item["object"]
    ready_before = z3.Int(key + ": ready_before")
    running_before = z3.Int(key + ": running_before")
    ready_after = z3.Int(key + ": ready_after")
    running_after = z3.Int(key + ": running_after")
    _pin(parts, key, item, "ready_before", ready_before)
    _pin(parts, key, item, "running_before", running_before)
    parts["change"].append(ready_after == _fact(item["ready_after"], "ready_after"))
    parts["change"].append(running_after == _fact(item["running_after"], "running_after"))
    name = "I5 " + key
    parts["rules"][name] = z3.And(
        z3.Or(ready_after >= 1, ready_after >= ready_before),
        z3.Or(running_after >= 1, running_after >= running_before),
    )
    parts["shown"][name] = {
        "ready pods selected before": ready_before,
        "ready pods selected after": ready_after,
        "running pods selected before": running_before,
        "running pods selected after": running_after,
    }
    if item.get("ready_before") == 0:
        parts["already_broken"].append(name)


def _pin(parts: dict[str, Any], key: str, item: dict[str, Any], field: str, variable: z3.ArithRef) -> None:
    """Add a snapshot fact: the variable is within 0..INT32_MAX, and equals the value if it is known."""
    parts["facts"].append(variable >= 0)
    parts["facts"].append(variable <= INT32_MAX)
    value = item.get(field)
    if value is None:
        parts["missing"].append(key + ": " + field)
        return
    parts["facts"].append(variable == _fact(value, field))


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


def _bool_fact(item: dict[str, Any], name: str) -> bool:
    value = item.get(name)
    if not isinstance(value, bool):
        raise EncodingError(f"{name} must be true or false, got {value!r}")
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
    violated: list[str] | None = None,
    counterexample: dict[str, Any] | None = None,
    error: str | None = None,
    formula: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The result the worker sends back: Z3's raw answer, the rules checked and broken, the
    counterexample, rules already broken before the command, missing facts, solver time, any error
    and the formula as text."""
    return {
        "z3_result": z3_result,
        "checked_invariants": checked,
        "violated_invariants": violated or [],
        "counterexample": counterexample,
        "pre_state_violations": parts["already_broken"],
        "missing_facts": parts["missing"],
        "solver_ms": (time.perf_counter() - started) * 1000.0,
        "error": error,
        "formula": formula,
    }
