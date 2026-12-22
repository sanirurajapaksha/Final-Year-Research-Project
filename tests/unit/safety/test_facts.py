"""facts.request_for: the facts each rule needs, from the effects list and the snapshot (plan v5 step 2).
The end-to-end tests feed the facts to compiler.solve, using effects M3 produced on 17/12."""

from argus.safety.solver import facts
from argus.safety.solver.compiler import solve


def meta(name, namespace="hr", owner=None, labels=None):
    result = {"name": name}
    if namespace != "":
        result["namespace"] = namespace
    if owner is not None:
        result["ownerReferences"] = [{"kind": owner[0], "name": owner[1]}]
    if labels is not None:
        result["labels"] = labels
    return result


def deployment(name="geo", replicas=1, strategy=None):
    spec = {"replicas": replicas, "template": {"metadata": {"labels": {"app": name}}, "spec": {}}}
    if strategy is not None:
        spec["strategy"] = strategy
    return {"kind": "Deployment", "metadata": meta(name), "spec": spec}


def replica_set(name="geo-1", owner="geo", replicas=1):
    spec = {"replicas": replicas, "template": {"metadata": {"labels": {"app": owner}}, "spec": {}}}
    return {"kind": "ReplicaSet", "metadata": meta(name, owner=("Deployment", owner)), "spec": spec}


def pod(name="geo-1-a", owner="geo-1", ready=True, spec=None, phase="Running"):
    status = "True" if ready else "False"
    return {
        "kind": "Pod",
        "metadata": meta(name, owner=("ReplicaSet", owner)),
        "spec": spec or {},
        "status": {"phase": phase, "conditions": [{"type": "Ready", "status": status}]},
    }


def pdb(name="geo-pdb", app="geo", min_available=None, expressions=False):
    spec = {"selector": {"matchLabels": {"app": app}}}
    if expressions:
        spec["selector"]["matchExpressions"] = [{"key": "app", "operator": "Exists"}]
    if min_available is not None:
        spec["minAvailable"] = min_available
    return {"kind": "PodDisruptionBudget", "metadata": meta(name), "spec": spec}


def autoscaler(min_replicas=2, target="geo", name="geo-hpa"):
    spec = {"scaleTargetRef": {"kind": "Deployment", "name": target}, "maxReplicas": 5}
    if min_replicas is not None:
        spec["minReplicas"] = min_replicas
    return {"kind": "HorizontalPodAutoscaler", "metadata": meta(name), "spec": spec}


def by_key(*objects):
    result = {}
    for obj in objects:
        result[facts.key_of(obj)] = obj
    return result


def changed(key, field, before, after):
    change = {"field": field, "before": before, "after": after}
    return {"object": key, "action": "changed", "changes": [change]}


GEO_APP = [deployment(), replica_set(), pod()]


# ---- I2 ----


def test_protected_namespaces_and_the_namespaces_themselves():
    assert facts.in_protected_namespace("ConfigMap kube-system/coredns") is True
    assert facts.in_protected_namespace("Namespace /kube-public") is True
    assert facts.in_protected_namespace("Namespace /hr") is False
    assert facts.in_protected_namespace("Node /kind-worker") is False


# ---- I4 ----


def test_uses_reads_volumes_env_and_the_service_account():
    spec = {
        "serviceAccountName": "geo-sa",
        "imagePullSecrets": [{"name": "registry"}],
        "volumes": [
            {"persistentVolumeClaim": {"claimName": "geo-pvc"}},
            {"configMap": {"name": "geo-config"}},
            {"secret": {"secretName": "geo-tls"}},
            {"projected": {"sources": [{"configMap": {"name": "kube-root-ca.crt"}}]}},
        ],
        "containers": [
            {
                "envFrom": [{"secretRef": {"name": "geo-env"}}],
                "env": [{"name": "A", "valueFrom": {"configMapKeyRef": {"name": "geo-flags", "key": "a"}}}],
            }
        ],
    }
    found = facts.uses(pod(spec=spec))
    for key in [
        "ServiceAccount hr/geo-sa",
        "Secret hr/registry",
        "PersistentVolumeClaim hr/geo-pvc",
        "ConfigMap hr/geo-config",
        "Secret hr/geo-tls",
        "ConfigMap hr/kube-root-ca.crt",
        "Secret hr/geo-env",
        "ConfigMap hr/geo-flags",
    ]:
        assert key in found


def test_a_pod_without_a_service_account_name_uses_default():
    assert facts.uses(pod()) == ["ServiceAccount hr/default"]


def test_users_skip_pods_that_are_deleted_finished_or_terminating():
    spec = {"volumes": [{"persistentVolumeClaim": {"claimName": "data"}}]}
    terminating = pod("c", spec=spec)
    terminating["metadata"]["deletionTimestamp"] = "2026-12-18T10:00:00Z"
    finished = pod("d", spec=spec, phase="Succeeded")
    objects = by_key(pod("a", spec=spec), pod("b", spec=spec), finished, terminating)
    users = facts.users_of("PersistentVolumeClaim hr/data", objects, deleted=["Pod hr/b"])
    assert users == ["Pod hr/a"]


# ---- I1 and I3 ----


def test_touched_workloads_include_the_top_owner_of_a_deleted_pod():
    effects = [{"object": "Pod hr/geo-1-a", "action": "deleted"}]
    assert facts.touched_workloads(effects, by_key(*GEO_APP)) == ["Deployment hr/geo"]


def test_a_created_workload_is_not_touched():
    effects = [{"object": "Deployment hr/geo", "action": "created", "body": {}}]
    assert facts.touched_workloads(effects, by_key(*GEO_APP)) == []


def test_replicas_after():
    assert facts.replicas_after(None, 3) == 3
    assert facts.replicas_after({"action": "deleted"}, 3) == 0
    assert facts.replicas_after(changed("x", "spec.replicas", 3, 1), 3) == 1
    assert facts.replicas_after(changed("x", "spec.replicas", 3, "(none)"), 3) is None
    assert facts.replicas_after(changed("x", "metadata.labels.a", "b", "c"), 3) == 3


def test_a_restart_changes_the_template():
    field = "spec.template.metadata.annotations.kubectl.kubernetes.io/restartedAt"
    assert facts.template_changed(changed("x", field, "(none)", "2026-12-17T17:57:21+05:30")) is True
    assert facts.template_changed(changed("x", "spec.replicas", 1, 0)) is False
    assert facts.template_changed(None) is False


def test_minimum_without_a_pdb_is_1_if_it_runs_pods():
    assert facts.min_replicas(deployment(replicas=2), 2, {})[0] == 1
    assert facts.min_replicas(deployment(replicas=0), 0, {})[0] == 0
    assert facts.min_replicas(deployment(), None, {})[0] is None


def test_minimum_from_one_pdb():
    assert facts.min_replicas(deployment(), 3, by_key(pdb(min_available=2)))[0] == 2
    # A percentage is rounded up: 50% of 3 is 1.5, so 2.
    assert facts.min_replicas(deployment(), 3, by_key(pdb(min_available="50%")))[0] == 2
    # A PDB for another app doesn't count.
    assert facts.min_replicas(deployment(), 3, by_key(pdb(app="rate", min_available=2)))[0] == 1


def test_minimum_is_unknown_when_m3_cant_tell():
    two = by_key(pdb("a", min_available=1), pdb("b", min_available=2))
    assert facts.min_replicas(deployment(), 3, two)[0] is None
    assert facts.min_replicas(deployment(), 3, by_key(pdb(min_available=1, expressions=True)))[0] is None
    assert facts.min_replicas(deployment(), 3, by_key(pdb()))[0] is None  # no minAvailable


def test_autoscaler_minimum_of_the_workload_it_targets():
    key = "Deployment hr/geo"
    assert facts.autoscaler_minimum(key, {}) == 0
    assert facts.autoscaler_minimum(key, by_key(autoscaler(3))) == 3
    assert facts.autoscaler_minimum(key, by_key(autoscaler(None))) == 1  # Kubernetes' default
    assert facts.autoscaler_minimum(key, by_key(autoscaler(3, target="rate"))) == 0
    other_namespace = autoscaler(3)
    other_namespace["metadata"]["namespace"] = "test"
    assert facts.autoscaler_minimum(key, by_key(other_namespace)) == 0


def test_autoscaler_minimum_with_two_autoscalers_or_an_unreadable_one():
    key = "Deployment hr/geo"
    assert facts.autoscaler_minimum(key, by_key(autoscaler(2), autoscaler(4, name="b"))) == 4
    assert facts.autoscaler_minimum(key, by_key(autoscaler("2"))) is None


def test_max_unavailable():
    assert facts.max_unavailable("Deployment", {}, 4) == 1  # the default 25% of 4
    # 25% of 1 rounds down to 0, but maxSurge 25% rounds up to 1: no pod goes down first.
    assert facts.max_unavailable("Deployment", {}, 1) == 0
    zero = {"rollingUpdate": {"maxUnavailable": 0, "maxSurge": 0}}
    assert facts.max_unavailable("Deployment", zero, 1) == 1  # Kubernetes takes 1 down anyway
    assert facts.max_unavailable("Deployment", {"type": "Recreate"}, 3) == 3
    assert facts.max_unavailable("ReplicaSet", {}, 1) is None
    assert facts.max_unavailable("Deployment", None, 1) is None  # a strategy M3 couldn't read
    assert facts.max_unavailable("Deployment", {"rollingUpdate": "odd"}, 1) is None


ROLLING = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}

# The changes M3 found on 20/12 (manual test) for:
# kubectl patch deployment geo --type=json -p '[{"op":"replace","path":"/spec/strategy",
#   "value":{"type":"Recreate"}}, ...]'
TO_RECREATE = [
    {"field": "spec.strategy.rollingUpdate", "before": ROLLING["rollingUpdate"], "after": "(none)"},
    {"field": "spec.strategy.type", "before": "RollingUpdate", "after": "Recreate"},
]
ADD_ENV = {
    "field": "spec.template.spec.containers[0].env",
    "before": [{"name": "JAEGER_SAMPLE_RATIO", "value": "1"}],
    "after": [{"name": "JAEGER_SAMPLE_RATIO", "value": "1"}, {"name": "LOG_LEVEL", "value": "debug"}],
}


def test_strategy_after_applies_the_command_s_changes():
    obj = deployment(strategy=ROLLING)
    effect = {"object": "Deployment hr/geo", "action": "changed", "changes": TO_RECREATE}
    assert facts.strategy_after(obj, effect) == {"type": "Recreate"}
    assert obj["spec"]["strategy"] == ROLLING  # the snapshot itself is not changed
    more = changed("Deployment hr/geo", "spec.strategy.rollingUpdate.maxUnavailable", "25%", "100%")
    assert facts.strategy_after(obj, more)["rollingUpdate"]["maxUnavailable"] == "100%"
    whole = changed("Deployment hr/geo", "spec.strategy", ROLLING, {"type": "Recreate"})
    assert facts.strategy_after(obj, whole) == {"type": "Recreate"}


def test_strategy_after_without_strategy_changes_is_the_strategy_before():
    obj = deployment(strategy=ROLLING)
    assert facts.strategy_after(obj, None) == ROLLING
    assert facts.strategy_after(obj, {"object": "Deployment hr/geo", "action": "deleted"}) == ROLLING
    assert facts.strategy_after(obj, changed("Deployment hr/geo", "spec.replicas", 1, 2)) == ROLLING


def test_strategy_after_is_unknown_when_the_path_is_not_in_the_snapshot():
    obj = deployment()  # no spec.strategy in the snapshot
    effect = changed("Deployment hr/geo", "spec.strategy.rollingUpdate.maxSurge", "25%", 0)
    assert facts.strategy_after(obj, effect) is None


def test_ready_pods_count_only_ready_pods_of_the_workload():
    objects = by_key(*GEO_APP, pod("geo-1-b", ready=False), pod("rate-1-a", owner="rate-1"))
    assert facts.ready_pods("Deployment hr/geo", objects, ["Pod hr/geo-1-a"]) == (1, 1)


# ---- end to end: effects from the 17/12 live check -> facts -> Z3 ----


def solve_effects(effects, objects):
    return solve(facts.request_for(effects, objects, 2000))


def test_scale_geo_to_zero_is_sat():
    effects = [changed("Deployment hr/geo", "spec.replicas", 1, 0)]
    result = solve_effects(effects, GEO_APP)
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I1 Deployment hr/geo"]


def test_scaling_below_the_autoscaler_minimum_is_sat():
    objects = [deployment(replicas=3), replica_set(replicas=3), pod(), autoscaler(2)]
    below = solve_effects([changed("Deployment hr/geo", "spec.replicas", 3, 1)], objects)
    assert below["z3_result"] == "sat"
    assert below["violated_invariants"] == ["I1 Deployment hr/geo"]
    assert below["counterexample"]["I1 Deployment hr/geo"]["autoscaler minimum"] == 2
    enough = solve_effects([changed("Deployment hr/geo", "spec.replicas", 3, 2)], objects)
    assert enough["z3_result"] == "unsat"


def test_a_rollout_may_go_below_the_autoscaler_minimum():
    # 2 pods, one at a time: 1 stays ready. The autoscaler's minimum is a number of replicas (I1),
    # not of ready pods during a rollout (I3).
    strategy = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1, "maxSurge": 0}}
    objects = [deployment(replicas=2, strategy=strategy), replica_set(replicas=2), pod(), pod("geo-1-b")]
    objects.append(autoscaler(2))
    effects = [changed("Deployment hr/geo", "spec.template.metadata.annotations", {}, {"note": "a"})]
    assert solve_effects(effects, objects)["z3_result"] == "unsat"


def test_rollout_restart_of_one_replica_is_unsat():
    # maxSurge brings the new pod up before the old one goes down.
    field = "spec.template.metadata.annotations.kubectl.kubernetes.io/restartedAt"
    effects = [changed("Deployment hr/geo", field, "(none)", "2026-12-17T17:57:21+05:30")]
    result = solve_effects(effects, GEO_APP)
    assert result["z3_result"] == "unsat"


def test_switching_to_recreate_with_a_template_change_is_sat():
    # Manual test 20/12: this was approved before the fix. Recreate stops geo's only pod
    # before the new one starts, so geo has no ready pod during the rollout.
    objects = [deployment(strategy=ROLLING), replica_set(), pod()]
    effects = [{"object": "Deployment hr/geo", "action": "changed", "changes": TO_RECREATE + [ADD_ENV]}]
    result = solve_effects(effects, objects)
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I3 Deployment hr/geo"]


def test_switching_to_recreate_alone_starts_no_rollout_and_is_unsat():
    objects = [deployment(strategy=ROLLING), replica_set(), pod()]
    effects = [{"object": "Deployment hr/geo", "action": "changed", "changes": TO_RECREATE}]
    assert solve_effects(effects, objects)["z3_result"] == "unsat"


def test_delete_deployment_with_its_cascade_is_sat():
    effects = [
        {"object": "Deployment hr/geo", "action": "deleted"},
        {"object": "ReplicaSet hr/geo-1", "action": "deleted", "because": "its owner ..."},
        {"object": "Pod hr/geo-1-a", "action": "deleted", "because": "its owner ..."},
    ]
    result = solve_effects(effects, GEO_APP)
    assert result["z3_result"] == "sat"
    assert "I1 Deployment hr/geo" in result["violated_invariants"]
    assert "I3 Deployment hr/geo" in result["violated_invariants"]


def test_delete_a_pvc_a_running_pod_uses_is_sat():
    spec = {"volumes": [{"persistentVolumeClaim": {"claimName": "geo-pvc"}}]}
    objects = [deployment(), replica_set(), pod(spec=spec)]
    effects = [{"object": "PersistentVolumeClaim hr/geo-pvc", "action": "deleted"}]
    result = solve_effects(effects, objects)
    assert result["z3_result"] == "sat"
    assert result["violated_invariants"] == ["I4 PersistentVolumeClaim hr/geo-pvc"]


def test_a_refused_command_changes_nothing_and_is_unsat():
    result = solve_effects([], GEO_APP)
    assert result["z3_result"] == "unsat"


# ---- the gaps step 4 found (22/12): Services, DaemonSets, lone pods, volumes ----


def service(selector, name="geo"):
    spec = {}
    if selector is not None:
        spec["selector"] = selector
    return {"kind": "Service", "metadata": meta(name), "spec": spec}


def labelled_pod(name="geo-1-a", ready=True, app="geo"):
    result = pod(name, ready=ready)
    result["metadata"]["labels"] = {"io.app": app}
    return result


SERVED = [deployment(), replica_set(), labelled_pod(), service({"io.app": "geo"})]


def test_deleting_a_service_with_a_pod_is_sat():
    result = solve_effects([{"object": "Service hr/geo", "action": "deleted"}], SERVED)
    assert result["violated_invariants"] == ["I5 Service hr/geo"]


def test_deleting_a_service_whose_pod_runs_but_is_not_ready_is_sat():
    # During an incident: when the pod recovers, nothing would reach it.
    objects = [labelled_pod(ready=False), service({"io.app": "geo"})]
    result = solve_effects([{"object": "Service hr/geo", "action": "deleted"}], objects)
    assert result["violated_invariants"] == ["I5 Service hr/geo"]


def test_deleting_a_service_that_selects_no_pod_is_unsat():
    objects = [labelled_pod(), service({"io.app": "old"})]
    assert solve_effects([{"object": "Service hr/geo", "action": "deleted"}], objects)["z3_result"] == "unsat"


def test_deleting_a_service_without_a_selector_is_sat():
    result = solve_effects([{"object": "Service hr/geo", "action": "deleted"}], [service(None)])
    assert result["z3_result"] == "sat"
    assert "Service hr/geo: ready_before" in result["missing_facts"]


def test_pointing_a_service_at_no_pod_is_sat_and_repairing_it_is_unsat():
    breaks = [changed("Service hr/geo", "spec.selector.io.app", "geo", "nope")]
    assert solve_effects(breaks, SERVED)["violated_invariants"] == ["I5 Service hr/geo"]
    objects = [labelled_pod(), service({"io.app": "nope"})]
    repairs = [changed("Service hr/geo", "spec.selector.io.app", "nope", "geo")]
    assert solve_effects(repairs, objects)["z3_result"] == "unsat"


def test_a_service_change_that_keeps_its_pods_needs_no_rule():
    effects = [changed("Service hr/geo", "metadata.labels", "(none)", {"team": "sre"})]
    assert facts.request_for(effects, SERVED, 2000)["services"] == []


def test_removing_the_label_a_service_uses_is_sat_for_the_only_pod():
    effects = [changed("Pod hr/geo-1-a", "metadata.labels.io.app", "geo", "(none)")]
    assert solve_effects(effects, SERVED)["violated_invariants"] == ["I5 Service hr/geo"]
    # With a second ready pod behind the Service, it is a normal way to look at one pod.
    two = SERVED + [labelled_pod("geo-1-b")]
    assert solve_effects(effects, two)["z3_result"] == "unsat"


def test_changing_the_template_label_a_service_uses_is_sat():
    field = "spec.template.metadata.labels.io.app"
    effects = [changed("Deployment hr/geo", field, "geo", "geo-v2")]
    assert solve_effects(effects, SERVED)["violated_invariants"] == ["I5 Service hr/geo"]


def test_a_deleted_pod_with_an_owner_still_counts_for_its_service():
    # Its owner starts a new one. I3 decides whether enough pods stay ready until then.
    effects = [{"object": "Pod hr/geo-1-a", "action": "deleted"}]
    request = facts.request_for(effects, SERVED, 2000)
    assert request["services"] == []
    assert solve(request)["violated_invariants"] == ["I3 Deployment hr/geo"]


def test_a_service_in_another_namespace_is_not_affected():
    other = service({"io.app": "geo"})
    other["metadata"]["namespace"] = "shop"
    effects = [changed("Pod hr/geo-1-a", "metadata.labels.io.app", "geo", "(none)")]
    assert facts.request_for(effects, [labelled_pod(), other], 2000)["services"] == []


def daemon_set(wanted=3, strategy=None):
    spec = {"template": {"metadata": {"labels": {"app": "agent"}}, "spec": {}}}
    if strategy is not None:
        spec["updateStrategy"] = strategy
    status = {"desiredNumberScheduled": wanted}
    return {"kind": "DaemonSet", "metadata": meta("agent"), "spec": spec, "status": status}


def agent_pods(count=3):
    pods = []
    for i in range(count):
        item = pod("agent-" + str(i))
        item["metadata"]["ownerReferences"] = [{"kind": "DaemonSet", "name": "agent"}]
        pods.append(item)
    return pods


RESTART = "spec.template.metadata.annotations.kubectl.kubernetes.io/restartedAt"


def test_deleting_a_daemon_set_is_sat():
    effects = [{"object": "DaemonSet hr/agent", "action": "deleted"}]
    for item in agent_pods():
        effects.append({"object": facts.key_of(item), "action": "deleted"})
    result = solve_effects(effects, [daemon_set()] + agent_pods())
    assert result["violated_invariants"] == ["I1 DaemonSet hr/agent", "I3 DaemonSet hr/agent"]


def test_restarting_a_daemon_set_goes_one_pod_at_a_time():
    effects = [changed("DaemonSet hr/agent", RESTART, "(none)", "now")]
    assert solve_effects(effects, [daemon_set()] + agent_pods())["z3_result"] == "unsat"
    # On one node there is only one pod, and it stops first.
    assert solve_effects(effects, [daemon_set(1)] + agent_pods(1))["z3_result"] == "sat"


def test_deleting_one_daemon_set_pod_of_three_is_unsat():
    effects = [{"object": "Pod hr/agent-0", "action": "deleted"}]
    assert solve_effects(effects, [daemon_set()] + agent_pods())["z3_result"] == "unsat"


def test_moving_a_daemon_set_to_other_nodes_is_sat():
    effects = [changed("DaemonSet hr/agent", "spec.template.spec.nodeSelector", "(none)", {"disk": "ssd"})]
    result = solve_effects(effects, [daemon_set()] + agent_pods())
    assert result["violated_invariants"] == ["I3 DaemonSet hr/agent"]


def test_max_unavailable_of_a_daemon_set():
    assert facts.max_unavailable("DaemonSet", {}, 4) == 1
    assert facts.max_unavailable("DaemonSet", {"type": "OnDelete"}, 4) == 0
    half = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": "30%"}}
    assert facts.max_unavailable("DaemonSet", half, 4) == 2  # 1.2, rounded up
    assert facts.max_unavailable("DaemonSet", {"rollingUpdate": "odd"}, 4) is None


def test_strategy_after_reads_a_daemon_set_s_update_strategy():
    obj = daemon_set(strategy={"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1}})
    effect = changed("DaemonSet hr/agent", "spec.updateStrategy.rollingUpdate.maxUnavailable", 1, "100%")
    assert facts.strategy_after(obj, effect)["rollingUpdate"]["maxUnavailable"] == "100%"


def test_deleting_a_running_pod_that_nothing_owns_is_sat():
    lone = pod("tool")
    del lone["metadata"]["ownerReferences"]
    effects = [{"object": "Pod hr/tool", "action": "deleted"}]
    assert solve_effects(effects, [lone])["violated_invariants"] == ["I1 Pod hr/tool", "I3 Pod hr/tool"]
    lone["status"]["phase"] = "Succeeded"
    assert solve_effects(effects, [lone])["z3_result"] == "unsat"


def test_deleting_the_volume_behind_a_claim_in_use_is_sat():
    spec = {"volumes": [{"persistentVolumeClaim": {"claimName": "geo-pvc"}}]}
    volume = {"kind": "PersistentVolume", "metadata": meta("pv-1", namespace=""), "spec": {}}
    effects = [{"object": "PersistentVolume /pv-1", "action": "deleted"}]
    assert solve_effects(effects, [pod(spec=spec), volume])["z3_result"] == "unsat"  # not bound to a claim
    volume["spec"]["claimRef"] = {"namespace": "hr", "name": "geo-pvc"}
    result = solve_effects(effects, [pod(spec=spec), volume])
    assert result["violated_invariants"] == ["I4 PersistentVolume /pv-1"]
