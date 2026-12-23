"""compiler.solve with the built-in rules: every rule with a safe and an unsafe case, plus edge cases.
Rules in the same format that a user could write are at the end."""

import pytest

from argus.safety.rules import Rules, read_rules
from argus.safety.solver.compiler import INT32_MAX, EncodingError, solve

GEO = "Deployment hr/geo"


def workload(key=GEO, **changes):
    """One workload: 3 replicas, minimum 2, 3 ready pods, no change. Override any fact."""
    facts = {
        "replicas_before": 3,
        "replicas_after": 3,
        "minimum": 2,
        "autoscaler_minimum": 0,
        "ready_before": 3,
        "ready_deleted": 0,
        "max_unavailable": 0,
        "ready_during": 3,
    }
    facts.update(changes)
    return {"object": key, "for_each": "workload", "facts": facts, "notes": {"minimum_from": "test"}}


def service(**changes):
    """One Service: one ready pod before, none after. Override any fact."""
    facts = {
        "selected_ready_before": 1,
        "selected_ready_after": 0,
        "selected_running_before": 1,
        "selected_running_after": 0,
    }
    facts.update(changes)
    return {"object": "Service hr/geo", "for_each": "service", "facts": facts, "notes": {}}


def changed_object(key, protected):
    facts = {"in_protected_namespace": protected}
    return {"object": key, "for_each": "changed object", "facts": facts, "notes": {}}


def deleted_object(key, used_by):
    facts = {"used_by_running_pod": len(used_by) > 0}
    return {"object": key, "for_each": "deleted object", "facts": facts, "notes": {"used_by": used_by}}


def request(*cases, rules=None):
    if rules is None:
        rules = Rules()
    return {"cases": list(cases), "rules": rules.in_use(), "timeout_ms": 2000}


# ---- no rules ----


def test_a_command_that_touches_nothing_is_unsat():
    result = solve(request())
    assert result["z3_result"] == "unsat"
    assert result["checked_invariants"] == []


# ---- I2 protected namespaces ----


def test_i2_a_change_in_a_protected_namespace_is_sat():
    result = solve(request(changed_object("ConfigMap kube-system/coredns", True)))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I2 ConfigMap kube-system/coredns"]
    shown = result["counterexample"]["I2 ConfigMap kube-system/coredns"]
    assert shown == {"in protected namespace": True}


def test_i2_a_change_elsewhere_is_unsat():
    result = solve(request(changed_object("ConfigMap hr/geo-config", False)))
    assert result["z3_result"] == "unsat"


# ---- I4 in use ----


def test_i4_deleting_what_a_running_pod_uses_is_sat():
    result = solve(request(deleted_object("PersistentVolumeClaim hr/geo-pvc", ["Pod hr/geo-1"])))
    assert result["z3_result"] == "sat"
    shown = result["counterexample"]["I4 PersistentVolumeClaim hr/geo-pvc"]
    assert shown == {"used by running pod": True, "used by": ["Pod hr/geo-1"]}


def test_i4_deleting_what_no_pod_uses_is_unsat():
    result = solve(request(deleted_object("ConfigMap hr/old", [])))
    assert result["z3_result"] == "unsat"


# ---- I1 minimum replicas ----


def test_i1_scale_below_the_minimum_is_sat():
    result = solve(request(workload(replicas_after=1)))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]
    shown = result["counterexample"]["I1 " + GEO]
    assert shown["replicas after"] == 1
    assert shown["minimum"] == 2


def test_i1_scale_to_the_minimum_is_unsat():
    result = solve(request(workload(replicas_after=2)))
    assert result["z3_result"] == "unsat"


def test_i1_a_partial_repair_of_a_broken_workload_is_unsat():
    # Already below its minimum (0 < 2); 0 -> 1 is not worse, so it is approved.
    item = workload(replicas_before=0, replicas_after=1, ready_before=0)
    result = solve(request(item))
    assert result["z3_result"] == "unsat"
    assert "I1 " + GEO in result["pre_state_violations"]


def test_i1_making_a_broken_workload_worse_is_sat():
    item = workload(replicas_before=1, replicas_after=0, ready_before=1)
    result = solve(request(item))
    assert result["z3_result"] == "sat"


def test_i1_negative_replicas_after_is_sat():
    result = solve(request(workload(replicas_after=-1)))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]


def test_i1_replicas_above_int32_is_sat():
    result = solve(request(workload(replicas_after=INT32_MAX + 1)))
    assert result["z3_result"] == "sat"


def test_i1_an_unknown_minimum_blocks_a_scale_down():
    result = solve(request(workload(minimum=None, replicas_after=2)))
    assert result["z3_result"] == "sat"
    assert GEO + ": minimum" in result["missing_facts"]


def test_i1_an_unknown_minimum_still_approves_a_scale_up():
    result = solve(request(workload(minimum=None, replicas_after=4)))
    assert result["z3_result"] == "unsat"


def test_i1_scale_below_the_autoscaler_minimum_is_sat():
    # Above the minimum (2), but below the autoscaler's (3).
    item = workload(replicas_before=4, replicas_after=2, autoscaler_minimum=3)
    result = solve(request(item))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]


def test_i1_scale_to_the_autoscaler_minimum_or_up_towards_it_is_unsat():
    enough = workload(replicas_before=4, replicas_after=3, autoscaler_minimum=3)
    assert solve(request(enough))["z3_result"] == "unsat"
    closer = workload(replicas_before=1, replicas_after=2, autoscaler_minimum=3)
    result = solve(request(closer))
    assert result["z3_result"] == "unsat"
    assert "I1 " + GEO in result["pre_state_violations"]


def test_i1_an_unknown_autoscaler_minimum_blocks_a_scale_down():
    result = solve(request(workload(replicas_after=2, autoscaler_minimum=None)))
    assert result["z3_result"] == "sat"
    assert GEO + ": autoscaler_minimum" in result["missing_facts"]


def test_i1_an_unreadable_new_replica_count_is_sat():
    result = solve(request(workload(replicas_after=None)))
    assert result["z3_result"] == "sat"
    assert GEO + ": replicas_after" in result["missing_facts"]


def test_i1_a_deleted_workload_with_a_minimum_is_sat():
    result = solve(request(workload(replicas_after=0, ready_deleted=3, ready_during=0)))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO, "I3 " + GEO]


# ---- I3 ready pods while pods go down ----


def test_i3_a_rollout_that_keeps_the_minimum_is_unsat():
    # 3 ready, at most 1 down at a time: 2 stay, the minimum is 2.
    result = solve(request(workload(ready_during={"from": 2, "to": 3})))
    assert result["z3_result"] == "unsat"


def test_i3_a_rollout_that_can_drop_below_the_minimum_is_sat():
    # Z3 tries every number of the range: 2 and 3 are fine, 1 is not.
    result = solve(request(workload(ready_during={"from": 1, "to": 3})))
    assert result["z3_result"] == "sat"
    shown = result["counterexample"]["I3 " + GEO]
    assert shown == {"minimum": 2, "ready before": 3, "ready during": 1, "minimum from": "test"}


def test_i3_restarting_a_workload_with_no_ready_pods_is_unsat():
    # A crashing deployment: no pod is ready, so a restart can't make it worse.
    item = workload(replicas_before=1, replicas_after=1, minimum=1, ready_before=0, ready_during=0)
    result = solve(request(item))
    assert result["z3_result"] == "unsat"
    assert "I3 " + GEO in result["pre_state_violations"]


def test_i3_an_unknown_number_of_ready_pods_is_sat():
    result = solve(request(workload(ready_during=None)))
    assert result["z3_result"] == "sat"
    assert GEO + ": ready_during" in result["missing_facts"]


def test_i3_deleting_the_last_ready_pod_is_sat():
    item = workload(replicas_before=1, replicas_after=1, minimum=1, ready_before=1, ready_during=0)
    result = solve(request(item))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I3 " + GEO]


def test_i3_deleting_one_of_three_ready_pods_is_unsat():
    result = solve(request(workload(ready_deleted=1, ready_during=2)))
    assert result["z3_result"] == "unsat"


# ---- I5 Services keep a pod ----


def test_i5_a_service_that_loses_its_last_pod_is_sat():
    result = solve(request(service()))
    assert result["z3_result"] == "sat"
    assert result["counterexample"]["I5 Service hr/geo"] == {
        "selected ready before": 1,
        "selected ready after": 0,
        "selected running before": 1,
        "selected running after": 0,
    }


def test_i5_a_service_that_keeps_one_ready_pod_is_unsat():
    item = service(
        selected_ready_before=3, selected_running_before=3, selected_ready_after=1, selected_running_after=1
    )
    assert solve(request(item))["z3_result"] == "unsat"


def test_i5_losing_the_only_ready_pod_is_sat_even_if_another_one_runs():
    item = service(
        selected_ready_before=1, selected_running_before=2, selected_ready_after=0, selected_running_after=1
    )
    assert solve(request(item))["z3_result"] == "sat"


def test_i5_giving_a_service_without_pods_a_pod_is_unsat():
    # The usual repair of a wrong selector.
    item = service(
        selected_ready_before=0, selected_running_before=0, selected_ready_after=1, selected_running_after=1
    )
    result = solve(request(item))
    assert result["z3_result"] == "unsat"
    assert result["pre_state_violations"] == ["I5 Service hr/geo"]


def test_i5_unknown_pods_before_are_sat():
    result = solve(request(service(selected_ready_before=None, selected_running_before=None)))
    assert result["z3_result"] == "sat"
    assert "Service hr/geo: selected_ready_before" in result["missing_facts"]


# ---- every broken rule is named ----


def test_every_workload_a_rollout_can_stop_is_named():
    # Step 4 (22/12): with several Recreate databases in one command, only one was named.
    items = []
    for name in ["a", "b", "c"]:
        may_be_ready = {"from": 0, "to": 1}
        if name == "c":
            may_be_ready = 1  # c keeps its pod
        item = workload("Deployment hr/" + name, replicas_before=1, replicas_after=1, minimum=1)
        item["facts"].update({"ready_before": 1, "ready_during": may_be_ready})
        items.append(item)
    result = solve(request(*items))
    assert result["violated_invariants"] == ["I3 Deployment hr/a", "I3 Deployment hr/b"]
    for name in result["violated_invariants"]:
        assert result["counterexample"][name]["ready during"] == 0


# ---- errors: never an APPROVE ----


def test_facts_that_contradict_the_change_are_an_error():
    # From 1 to -1 ready pods: no number fits, so no answer, never unsat.
    result = solve(request(workload(ready_before=1, ready_during={"from": 1, "to": -1})))
    assert result["z3_result"] is None
    assert "inconsistent" in result["error"]


def test_a_negative_snapshot_value_is_rejected():
    with pytest.raises(EncodingError):
        solve(request(workload(replicas_before=-1)))


def test_true_is_not_a_number():
    with pytest.raises(EncodingError):
        solve(request(workload(minimum=True)))


def test_a_text_is_not_a_fact():
    with pytest.raises(EncodingError):
        solve(request(workload(ready_during="3")))


def test_the_formula_is_returned_as_text():
    result = solve(request(workload(replicas_after=1)))
    assert "I1 " + GEO in result["formula"]["rules"]
    assert GEO + ": replicas_after == 1" in result["formula"]["change"]


# ---- rules the user switched off ----


def test_a_switched_off_rule_is_not_checked_and_the_others_still_are():
    stopped = workload(replicas_after=0, ready_deleted=3, ready_during=0)
    result = solve(request(stopped, rules=Rules(rules_off=["I1"])))
    assert result["checked_invariants"] == ["I3 " + GEO]
    assert result["violated_invariants"] == ["I3 " + GEO]
    result = solve(request(stopped, rules=Rules(rules_off=["I1", "I3"])))
    assert result["z3_result"] == "unsat"
    assert result["checked_invariants"] == []


def test_a_switched_off_rule_is_not_reported_as_already_broken():
    item = workload(replicas_before=1, replicas_after=1, ready_before=1, ready_during=1)
    assert solve(request(item))["pre_state_violations"] == ["I1 " + GEO, "I3 " + GEO]
    result = solve(request(item, rules=Rules(rules_off=["I1"])))
    assert result["pre_state_violations"] == ["I3 " + GEO]


# ---- the user's own rules, in the format of built_in_rules.toml ----


def own_rule(for_each, must_hold):
    """The request's rules with only this one in it."""
    text = '[mine]\nabout = "a test rule"\nfor_each = "' + for_each + '"\nmust_hold = "' + must_hold + '"'
    return Rules(checks=read_rules(text, "mine.toml"))


def test_a_users_rule_is_checked_and_named():
    rules = own_rule("workload", "replicas_after >= 3 or replicas_after >= replicas_before")
    result = solve(request(workload(replicas_after=2), rules=rules))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["mine " + GEO]
    shown = result["counterexample"]["mine " + GEO]
    assert shown == {"replicas before": 3, "replicas after": 2, "minimum from": "test"}
    # A repair towards the 3 pods is not worse, so it is approved.
    better = workload(replicas_before=1, replicas_after=2)
    assert solve(request(better, rules=rules))["z3_result"] == "unsat"


def test_a_users_rule_sees_the_worst_moment_of_a_rollout():
    rules = own_rule("workload", "ready_during >= 2")
    assert solve(request(workload(ready_during={"from": 2, "to": 3}), rules=rules))["z3_result"] == "unsat"
    assert solve(request(workload(ready_during={"from": 1, "to": 3}), rules=rules))["z3_result"] == "sat"


def test_a_users_rule_is_only_checked_for_what_it_is_about():
    rules = own_rule("service", "selected_ready_after >= 2")
    result = solve(request(workload(replicas_after=0), rules=rules))
    assert result["checked_invariants"] == []
    assert solve(request(service(), rules=rules))["violated_invariants"] == ["mine Service hr/geo"]


@pytest.mark.parametrize(
    ("must_hold", "holds"),
    [
        ("replicas_after == 3", True),
        ("replicas_after == 2", False),
        ("replicas_after != 3", False),
        ("replicas_after > 3", False),
        ("replicas_after > 2", True),
        ("replicas_after < 3", False),
        ("replicas_after <= 3", True),
        ("not replicas_after >= 3", False),
        ("2 <= replicas_after <= 4", True),
        ("4 <= replicas_after <= 5", False),
        # "and" comes before "or", as in Python: true or (true and false).
        ("replicas_after == 3 or replicas_after == 3 and minimum == 9", True),
    ],
)
def test_every_word_a_condition_may_use(must_hold, holds):
    result = solve(request(workload(), rules=own_rule("workload", must_hold)))
    assert (result["z3_result"] == "unsat") is holds


def test_a_true_or_false_fact_is_never_compared_like_a_number():
    # condition.py refuses this text; the solver checks again, in case a fact returns a wrong type.
    rule = {"name": "mine", "for_each": "changed object", "already_broken": None}
    rule["must_hold"] = [">=", "in_protected_namespace", 0]
    ask = {"cases": [changed_object("ConfigMap hr/a", True)], "rules": [rule], "timeout_ms": 2000}
    with pytest.raises(EncodingError):
        solve(ask)


def test_an_unknown_word_in_a_rule_is_an_error():
    rule = {"name": "mine", "for_each": "workload", "already_broken": None}
    rule["must_hold"] = ["plus", "minimum", "minimum"]
    with pytest.raises(EncodingError):
        solve({"cases": [workload()], "rules": [rule], "timeout_ms": 2000})
