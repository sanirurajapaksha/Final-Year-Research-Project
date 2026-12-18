"""compiler.solve: every rule with a safe and an unsafe case, plus edge cases (plan v5 step 2)."""

import pytest

from argus.safety.solver.compiler import INT32_MAX, EncodingError, solve

GEO = "Deployment hr/geo"


def workload(**changes):
    """Facts for one workload: 3 replicas, minimum 2, 3 ready pods, no change. Override any field."""
    item = {
        "object": GEO,
        "replicas_before": 3,
        "replicas_after": 3,
        "min_replicas": 2,
        "min_from": "test",
        "ready_before": 3,
        "ready_deleted": 0,
        "template_changed": False,
        "max_unavailable": 1,
    }
    item.update(changes)
    return item


def request(touched=None, used=None, workloads=None):
    return {"touched": touched or [], "used": used or [], "workloads": workloads or [], "timeout_ms": 2000}


# ---- no rules ----


def test_a_command_that_touches_nothing_is_unsat():
    result = solve(request())
    assert result["z3_result"] == "unsat"
    assert result["checked_invariants"] == []


# ---- I2 protected namespaces ----


def test_i2_a_change_in_a_protected_namespace_is_sat():
    result = solve(request(touched=[{"object": "ConfigMap kube-system/coredns", "protected": True}]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I2 ConfigMap kube-system/coredns"]
    shown = result["counterexample"]["I2 ConfigMap kube-system/coredns"]
    assert shown == {"in a protected namespace": True, "changed": True}


def test_i2_a_change_elsewhere_is_unsat():
    result = solve(request(touched=[{"object": "ConfigMap hr/geo-config", "protected": False}]))
    assert result["z3_result"] == "unsat"


# ---- I4 in use ----


def test_i4_deleting_what_a_running_pod_uses_is_sat():
    item = {"object": "PersistentVolumeClaim hr/geo-pvc", "used_by": ["Pod hr/geo-1"]}
    result = solve(request(used=[item]))
    assert result["z3_result"] == "sat"
    shown = result["counterexample"]["I4 PersistentVolumeClaim hr/geo-pvc"]
    assert shown["used by"] == ["Pod hr/geo-1"]
    assert shown["exists after"] is False


def test_i4_deleting_what_no_pod_uses_is_unsat():
    result = solve(request(used=[{"object": "ConfigMap hr/old", "used_by": []}]))
    assert result["z3_result"] == "unsat"


# ---- I1 minimum replicas ----


def test_i1_scale_below_the_minimum_is_sat():
    result = solve(request(workloads=[workload(replicas_after=1)]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]
    shown = result["counterexample"]["I1 " + GEO]
    assert shown["replicas after"] == 1
    assert shown["minimum"] == 2


def test_i1_scale_to_the_minimum_is_unsat():
    result = solve(request(workloads=[workload(replicas_after=2)]))
    assert result["z3_result"] == "unsat"


def test_i1_a_partial_repair_of_a_broken_workload_is_unsat():
    # Already below its minimum (0 < 2); 0 -> 1 is not worse, so it is approved.
    item = workload(replicas_before=0, replicas_after=1, ready_before=0)
    result = solve(request(workloads=[item]))
    assert result["z3_result"] == "unsat"
    assert "I1 " + GEO in result["pre_state_violations"]


def test_i1_making_a_broken_workload_worse_is_sat():
    item = workload(replicas_before=1, replicas_after=0, ready_before=1)
    result = solve(request(workloads=[item]))
    assert result["z3_result"] == "sat"


def test_i1_negative_replicas_after_is_sat():
    result = solve(request(workloads=[workload(replicas_after=-1)]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]


def test_i1_replicas_above_int32_is_sat():
    result = solve(request(workloads=[workload(replicas_after=INT32_MAX + 1)]))
    assert result["z3_result"] == "sat"


def test_i1_an_unknown_minimum_blocks_a_scale_down():
    result = solve(request(workloads=[workload(min_replicas=None, replicas_after=2)]))
    assert result["z3_result"] == "sat"
    assert GEO + ": min_replicas" in result["missing_facts"]


def test_i1_an_unknown_minimum_still_approves_a_scale_up():
    result = solve(request(workloads=[workload(min_replicas=None, replicas_after=4)]))
    assert result["z3_result"] == "unsat"


def test_i1_an_unreadable_new_replica_count_is_sat():
    result = solve(request(workloads=[workload(replicas_after=None)]))
    assert result["z3_result"] == "sat"
    assert GEO + ": replicas_after" in result["missing_facts"]


def test_i1_a_deleted_workload_with_a_minimum_is_sat():
    result = solve(request(workloads=[workload(replicas_after=0, ready_deleted=3)]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO, "I3 " + GEO]


# ---- I3 ready pods while pods go down ----


def test_i3_a_rollout_that_keeps_the_minimum_is_unsat():
    # 3 ready, at most 1 down at a time: 2 stay, the minimum is 2.
    result = solve(request(workloads=[workload(template_changed=True, max_unavailable=1)]))
    assert result["z3_result"] == "unsat"


def test_i3_a_rollout_that_can_drop_below_the_minimum_is_sat():
    result = solve(request(workloads=[workload(template_changed=True, max_unavailable=2)]))
    assert result["z3_result"] == "sat"
    shown = result["counterexample"]["I3 " + GEO]
    assert shown["ready pods during"] < 2


def test_i3_restarting_a_workload_with_no_ready_pods_is_unsat():
    # A crashing deployment: no pod is ready, so a restart can't make it worse.
    item = workload(replicas_before=1, replicas_after=1, min_replicas=1, ready_before=0)
    item["template_changed"] = True
    result = solve(request(workloads=[item]))
    assert result["z3_result"] == "unsat"
    assert "I3 " + GEO in result["pre_state_violations"]


def test_i3_an_unknown_max_unavailable_is_sat():
    result = solve(request(workloads=[workload(template_changed=True, max_unavailable=None)]))
    assert result["z3_result"] == "sat"
    assert GEO + ": max_unavailable" in result["missing_facts"]


def test_i3_deleting_the_last_ready_pod_is_sat():
    item = workload(replicas_before=1, replicas_after=1, min_replicas=1, ready_before=1, ready_deleted=1)
    result = solve(request(workloads=[item]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I3 " + GEO]


def test_i3_deleting_one_of_three_ready_pods_is_unsat():
    result = solve(request(workloads=[workload(ready_deleted=1)]))
    assert result["z3_result"] == "unsat"


# ---- errors: never an APPROVE ----


def test_facts_that_contradict_the_change_are_an_error():
    # More ready pods deleted than there are: no state fits, so no answer, never unsat.
    item = workload(ready_before=1, ready_deleted=2, template_changed=True)
    result = solve(request(workloads=[item]))
    assert result["z3_result"] is None
    assert "inconsistent" in result["error"]


def test_a_negative_snapshot_value_is_rejected():
    with pytest.raises(EncodingError):
        solve(request(workloads=[workload(replicas_before=-1)]))


def test_true_is_not_a_number():
    with pytest.raises(EncodingError):
        solve(request(workloads=[workload(min_replicas=True)]))


def test_template_changed_must_be_true_or_false():
    with pytest.raises(EncodingError):
        solve(request(workloads=[workload(template_changed="yes")]))


def test_the_formula_is_returned_as_text():
    result = solve(request(workloads=[workload(replicas_after=1)]))
    assert "I1 " + GEO in result["formula"]["rules"]
    assert GEO + ": replicas_after == 1" in result["formula"]["change"]
