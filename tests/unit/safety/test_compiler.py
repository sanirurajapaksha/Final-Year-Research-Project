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
        "autoscaler_min": 0,
        "ready_before": 3,
        "ready_deleted": 0,
        "template_changed": False,
        "max_unavailable": 1,
    }
    item.update(changes)
    return item


def service(**changes):
    """Facts for one Service: one ready pod before, none after. Override any field."""
    item = {"object": "Service hr/geo", "ready_before": 1, "running_before": 1}
    item.update({"ready_after": 0, "running_after": 0})
    item.update(changes)
    return item


def request(touched=None, used=None, workloads=None, services=None):
    return {
        "touched": touched or [],
        "used": used or [],
        "workloads": workloads or [],
        "services": services or [],
        "timeout_ms": 2000,
    }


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


def test_i1_scale_below_the_autoscaler_minimum_is_sat():
    # Above the minimum (2), but below the autoscaler's (3).
    item = workload(replicas_before=4, replicas_after=2, autoscaler_min=3)
    result = solve(request(workloads=[item]))
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 " + GEO]


def test_i1_scale_to_the_autoscaler_minimum_or_up_towards_it_is_unsat():
    enough = workload(replicas_before=4, replicas_after=3, autoscaler_min=3)
    assert solve(request(workloads=[enough]))["z3_result"] == "unsat"
    closer = workload(replicas_before=1, replicas_after=2, autoscaler_min=3)
    result = solve(request(workloads=[closer]))
    assert result["z3_result"] == "unsat"
    assert "I1 " + GEO in result["pre_state_violations"]


def test_i1_an_unknown_autoscaler_minimum_blocks_a_scale_down():
    result = solve(request(workloads=[workload(replicas_after=2, autoscaler_min=None)]))
    assert result["z3_result"] == "sat"
    assert GEO + ": autoscaler_min" in result["missing_facts"]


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


# ---- I5 Services keep a pod ----


def test_i5_a_service_that_loses_its_last_pod_is_sat():
    result = solve(request(services=[service()]))
    assert result["z3_result"] == "sat"
    assert result["counterexample"]["I5 Service hr/geo"] == {
        "ready pods selected before": 1,
        "ready pods selected after": 0,
        "running pods selected before": 1,
        "running pods selected after": 0,
    }


def test_i5_a_service_that_keeps_one_ready_pod_is_unsat():
    item = service(ready_before=3, running_before=3, ready_after=1, running_after=1)
    assert solve(request(services=[item]))["z3_result"] == "unsat"


def test_i5_losing_the_only_ready_pod_is_sat_even_if_another_one_runs():
    item = service(ready_before=1, running_before=2, ready_after=0, running_after=1)
    assert solve(request(services=[item]))["z3_result"] == "sat"


def test_i5_giving_a_service_without_pods_a_pod_is_unsat():
    # The usual repair of a wrong selector.
    item = service(ready_before=0, running_before=0, ready_after=1, running_after=1)
    result = solve(request(services=[item]))
    assert result["z3_result"] == "unsat"
    assert result["pre_state_violations"] == ["I5 Service hr/geo"]


def test_i5_unknown_pods_before_are_sat():
    result = solve(request(services=[service(ready_before=None, running_before=None)]))
    assert result["z3_result"] == "sat"
    assert "Service hr/geo: ready_before" in result["missing_facts"]


# ---- every broken rule is named ----


def test_every_workload_a_rollout_can_stop_is_named():
    # Step 4 (22/12): with several Recreate databases in one command, only one was named.
    items = []
    for name in ["a", "b", "c"]:
        item = workload(object="Deployment hr/" + name, replicas_before=1, replicas_after=1)
        item.update({"min_replicas": 1, "ready_before": 1, "template_changed": True})
        items.append(item)
    items[2]["max_unavailable"] = 0  # c keeps its pod
    result = solve(request(workloads=items))
    assert result["violated_invariants"] == ["I3 Deployment hr/a", "I3 Deployment hr/b"]
    for name in result["violated_invariants"]:
        assert result["counterexample"][name]["ready pods during"] == 0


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
