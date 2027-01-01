"""The facts (facts.py), their helpers (lookups.py) and the solver request (request.py).
The end-to-end tests feed the request to compiler.solve, using effects M3 produced on 17/12."""

import pytest

from argus.safety.effects.cluster_copy import key_of
from argus.safety.rules import Rules, read_rules
from argus.safety.solver import facts, lookups
from argus.safety.solver.compiler import solve
from argus.safety.solver.request import (
    not_counted,
    request_for,
    touched_workloads,
    with_doubtful_pods_down,
)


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
        result[key_of(obj)] = obj
    return result


def case(key, objects=(), effects=(), rules=None):
    """What a fact gets: one object, the snapshot and the command's effects."""
    by_effect = {}
    deleted = []
    for effect in effects:
        by_effect[effect["object"]] = effect
        if effect["action"] == "deleted":
            deleted.append(effect["object"])
    return facts.Case(key, by_effect.get(key), by_key(*objects), by_effect, deleted, rules or Rules())


def changed(key, field, before, after):
    change = {"field": field, "before": before, "after": after}
    return {"object": key, "action": "changed", "changes": [change]}


GEO = "Deployment hr/geo"
GEO_APP = [deployment(), replica_set(), pod()]


# ---- every fact has the same shape ----


@pytest.mark.parametrize("for_each", list(facts.FACTS))
def test_every_fact_says_what_it_means_and_has_its_own_name(for_each):
    names = []
    for functions in facts.FACTS.values():
        for fact in functions:
            names.append(fact.__name__)
    for fact in facts.FACTS[for_each]:
        assert fact.__doc__ and "\n" not in fact.__doc__  # one line: it is also in the README
        assert names.count(fact.__name__) == 1
    for name in facts.YES_NO:
        assert name in names


def test_every_fact_answers_a_number_a_range_true_or_false_or_none():
    objects = GEO_APP + [service({"app": "geo"})]
    effects = [{"object": key_of(obj), "action": "deleted"} for obj in objects]
    seen = []
    for item in request_for(effects, objects, 2000, Rules())["cases"]:
        for name, answer in item["facts"].items():
            seen.append(name)
            if name in facts.YES_NO:
                assert isinstance(answer, bool)
            elif isinstance(answer, dict):
                assert list(answer) == ["from", "to"]
            else:
                assert answer is None or type(answer) is int
    assert "in_protected_namespace" in seen and "ready_during" in seen


# ---- I2 ----


def test_protected_namespaces_and_the_namespaces_themselves():
    assert facts.in_protected_namespace(case("ConfigMap kube-system/coredns")) is True
    assert facts.in_protected_namespace(case("Namespace /kube-public")) is True
    assert facts.in_protected_namespace(case("Namespace /hr")) is False
    assert facts.in_protected_namespace(case("Node /kind-worker")) is False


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
    found = lookups.uses(pod(spec=spec))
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
    assert lookups.uses(pod()) == ["ServiceAccount hr/default"]


def test_users_skip_pods_that_are_deleted_finished_or_terminating():
    spec = {"volumes": [{"persistentVolumeClaim": {"claimName": "data"}}]}
    terminating = pod("c", spec=spec)
    terminating["metadata"]["deletionTimestamp"] = "2026-12-18T10:00:00Z"
    finished = pod("d", spec=spec, phase="Succeeded")
    objects = by_key(pod("a", spec=spec), pod("b", spec=spec), finished, terminating)
    users = lookups.users_of("PersistentVolumeClaim hr/data", objects, deleted=["Pod hr/b"])
    assert users == ["Pod hr/a"]


def test_used_by_running_pod_is_false_for_kinds_pods_do_not_use_by_name():
    assert facts.used_by_running_pod(case("Deployment hr/geo", GEO_APP)) is False
    assert facts.used_by_running_pod(case("ServiceAccount hr/default", GEO_APP)) is True


# ---- I1 and I3 ----


def test_touched_workloads_include_the_top_owner_of_a_deleted_pod():
    effects = [{"object": "Pod hr/geo-1-a", "action": "deleted"}]
    assert touched_workloads(effects, by_key(*GEO_APP)) == ["Deployment hr/geo"]


def created(obj):
    return {"object": key_of(obj), "action": "created", "body": obj}


def test_a_created_workload_is_touched_but_a_lone_new_pod_is_not():
    effects = [
        created(deployment("big")),
        created(pod("new")),
        created({"kind": "ConfigMap", "metadata": meta("c")}),
    ]
    assert touched_workloads(effects, by_key(*GEO_APP)) == ["Deployment hr/big"]


def test_the_facts_of_a_created_workload():
    big = case("Deployment hr/big", GEO_APP, [created(deployment("big", replicas=500))])
    assert facts.replicas_before(big) == 0
    assert facts.replicas_after(big) == 500
    assert facts.minimum(big) == 0
    assert facts.ready_during(big) == {"from": 0, "to": 0}


def test_a_created_daemon_set_has_at_most_one_pod_on_each_node():
    agent = {"kind": "DaemonSet", "metadata": meta("agent"), "spec": {"template": {}}}
    nodes = [{"kind": "Node", "metadata": {"name": name}} for name in ["w1", "w2", "w3"]]
    assert facts.replicas_after(case("DaemonSet hr/agent", nodes, [created(agent)])) == {"from": 0, "to": 3}


@pytest.mark.parametrize("replicas, broken", [(5, []), (500, ["at-most-5 Deployment hr/big"])])
def test_a_users_rule_is_checked_for_a_created_workload(replicas, broken):
    text = '[at-most-5]\nabout = "at most 5 pods"\nfor_each = "workload"\nmust_hold = "replicas_after <= 5"'
    rules = Rules()
    rules.checks.update(read_rules(text, "ours.toml"))
    effects = [created(deployment("big", replicas=replicas))]
    assert solve(request_for(effects, GEO_APP, 2000, rules))["violated_invariants"] == broken


def test_the_built_in_rules_let_new_workloads_and_services_be_created():
    agent = {"kind": "DaemonSet", "metadata": meta("agent"), "spec": {"template": {}}}
    new_services = [service({"io.app": "geo"}, "a"), service({"io.app": "nobody"}, "b"), service(None, "c")]
    objects = GEO_APP + [pdb(min_available=2, app="big")]
    effects = []
    for obj in [deployment("big"), agent] + new_services:
        effects.append(created(obj))
    result = solve(request_for(effects, objects, 2000, Rules()))
    assert result["z3_result"] == "unsat"
    assert result["pre_state_violations"] == []  # nothing new was broken before
    for name in ["I1 Deployment hr/big", "I1 DaemonSet hr/agent", "I5 Service hr/c"]:
        assert name in result["checked_invariants"]


def test_a_users_rule_is_checked_for_a_created_service():
    text = (
        '[served]\nabout = "a pod behind it"\nfor_each = "service"\nmust_hold = "selected_ready_after >= 1"'
    )
    rules = Rules()
    rules.checks.update(read_rules(text, "ours.toml"))
    objects = [deployment(), replica_set(), labelled_pod()]
    effects = [created(service({"io.app": "geo"}, "a")), created(service({"io.app": "nobody"}, "b"))]
    effects.append(created(service(None, "c")))  # no selector: M3 can't count its pods
    result = solve(request_for(effects, objects, 2000, rules))
    assert result["violated_invariants"] == ["served Service hr/b", "served Service hr/c"]


def test_not_counted_names_the_types_the_facts_need_and_m3_could_not_read():
    assert not_counted({}) == []
    assert not_counted({"secrets": "forbidden", "widgets.example.com": "forbidden"}) == []
    unread = {"replicasets.apps": "forbidden", "pods": "forbidden", "secrets": "forbidden"}
    assert not_counted(unread) == ["pods", "replicasets.apps"]


def replicas_after(effect):
    effects = []
    if effect is not None:
        effects.append(effect)
    return facts.replicas_after(case(GEO, [deployment(replicas=3)], effects))


def test_replicas_after():
    assert replicas_after(None) == 3
    assert replicas_after({"object": GEO, "action": "deleted"}) == 0
    assert replicas_after(changed(GEO, "spec.replicas", 3, 1)) == 1
    assert replicas_after(changed(GEO, "spec.replicas", 3, "(none)")) is None
    assert replicas_after(changed(GEO, "metadata.labels.a", "b", "c")) == 3


def test_a_restart_changes_the_template():
    field = "spec.template.metadata.annotations.kubectl.kubernetes.io/restartedAt"
    assert lookups.template_changed(changed("x", field, "(none)", "2026-12-17T17:57:21+05:30")) is True
    assert lookups.template_changed(changed("x", "spec.replicas", 1, 0)) is False
    assert lookups.template_changed(None) is False


def test_minimum_without_a_pdb_is_1_if_it_runs_pods():
    assert lookups.min_replicas(deployment(replicas=2), 2, {}, Rules())[0] == 1
    assert lookups.min_replicas(deployment(replicas=0), 0, {}, Rules())[0] == 0
    assert lookups.min_replicas(deployment(), None, {}, Rules())[0] is None


def test_minimum_from_one_pdb():
    assert lookups.min_replicas(deployment(), 3, by_key(pdb(min_available=2)), Rules())[0] == 2
    # A percentage is rounded up: 50% of 3 is 1.5, so 2.
    assert lookups.min_replicas(deployment(), 3, by_key(pdb(min_available="50%")), Rules())[0] == 2
    # A PDB for another app doesn't count.
    assert lookups.min_replicas(deployment(), 3, by_key(pdb(app="rate", min_available=2)), Rules())[0] == 1


def test_minimum_is_unknown_when_m3_cant_tell():
    two = by_key(pdb("a", min_available=1), pdb("b", min_available=2))
    assert lookups.min_replicas(deployment(), 3, two, Rules())[0] is None
    assert (
        lookups.min_replicas(deployment(), 3, by_key(pdb(min_available=1, expressions=True)), Rules())[0]
        is None
    )
    assert lookups.min_replicas(deployment(), 3, by_key(pdb()), Rules())[0] is None  # no minAvailable


def test_the_users_minimum():
    rules = Rules(minimum_pods={"hr/geo": 2})
    assert lookups.min_replicas(deployment(), 3, {}, rules) == (2, "the rules file")
    # With a PDB, the larger number counts, and an unreadable PDB stays unknown.
    assert lookups.min_replicas(deployment(), 3, by_key(pdb(min_available=1)), rules) == (2, "the rules file")
    assert lookups.min_replicas(deployment(), 3, by_key(pdb(min_available=3)), rules)[0] == 3
    assert lookups.min_replicas(deployment(), 3, by_key(pdb()), rules)[0] is None
    # Another workload keeps the default.
    assert lookups.min_replicas(deployment("rate"), 3, {}, rules)[0] == 1


def test_a_user_can_allow_a_workload_to_stop():
    rules = Rules(minimum_pods={"hr/geo": 0})
    assert lookups.min_replicas(deployment(), 1, {}, rules) == (0, "the rules file")
    objects = [deployment()]
    effects = [changed("Deployment hr/geo", "spec.replicas", 1, 0)]
    assert solve(request_for(effects, objects, 2000, rules))["z3_result"] == "unsat"
    assert solve(request_for(effects, objects, 2000, Rules()))["z3_result"] == "sat"


def test_the_users_minimum_counts_for_the_replica_sets_deleted_with_the_deployment():
    objects = GEO_APP
    effects = [{"object": key_of(obj), "action": "deleted"} for obj in objects]
    allowed = Rules(minimum_pods={"hr/geo": 0})
    assert solve(request_for(effects, objects, 2000, allowed))["z3_result"] == "unsat"
    # Not for another Deployment's ReplicaSet, and not without the setting.
    other = Rules(minimum_pods={"hr/rate": 0})
    assert solve(request_for(effects, objects, 2000, other))["z3_result"] == "sat"
    assert solve(request_for(effects, objects, 2000, Rules()))["z3_result"] == "sat"


# ---- a pod that may be crashing again and again ----

NOW = "2027-01-02T10:00:00Z"


def restarted_pod(restarts=4, last_began="2027-01-02T09:58:50Z", began="2027-01-02T09:59:45Z"):
    """A pod that is ready now. Its container's last run ended at 09:59:00, out of memory."""
    result = pod()
    last = {"reason": "OOMKilled", "startedAt": last_began, "finishedAt": "2027-01-02T09:59:00Z"}
    container = {"name": "geo", "ready": True, "restartCount": restarts}
    container["state"] = {"running": {"startedAt": began}}
    container["lastState"] = {"terminated": last}
    result["status"]["containerStatuses"] = [container]
    return result


@pytest.mark.parametrize(
    ("changed_pod", "taken_at", "expected"),
    [
        (restarted_pod(), NOW, True),
        (restarted_pod(restarts=3), NOW, False),  # a few restarts at the start are normal
        (restarted_pod(restarts=24, last_began="2027-01-01T08:00:00Z"), NOW, False),  # the node restarted
        (restarted_pod(), "2027-01-02T10:01:00Z", False),  # it runs longer than a minute: it recovered
        (restarted_pod(), "", False),  # the snapshot doesn't say when it was taken
        (pod(), NOW, False),
    ],
)
def test_may_be_crashing(changed_pod, taken_at, expected):
    assert lookups.may_be_crashing(changed_pod, taken_at) is expected


def test_doubtful_pods_count_as_not_ready_in_a_copy_only():
    objects = [deployment(), replica_set(), restarted_pod()]
    down, doubtful = with_doubtful_pods_down(objects, NOW)
    assert doubtful == ["Pod hr/geo-1-a"]
    assert lookups.is_ready(objects[2]) and not lookups.is_ready(down[2])
    assert with_doubtful_pods_down(GEO_APP, NOW) == (GEO_APP, [])


def test_the_users_protected_namespaces():
    rules = Rules(protected_namespaces=["payments"])
    assert facts.in_protected_namespace(case("ConfigMap payments/a", rules=rules)) is True
    assert facts.in_protected_namespace(case("ConfigMap hr/a", rules=rules)) is False


def test_a_switched_off_rule_does_not_go_to_the_solver():
    rules = Rules(rules_off=["I1"])
    effects = [changed("Deployment hr/geo", "spec.replicas", 1, 0)]
    ask = request_for(effects, [deployment()], 2000, rules)
    assert [rule["name"] for rule in ask["rules"]] == ["I2", "I3", "I4", "I5"]
    assert solve(ask)["z3_result"] == "unsat"


def test_autoscaler_minimum_of_the_workload_it_targets():
    assert facts.autoscaler_minimum(case(GEO)) == 0
    assert facts.autoscaler_minimum(case(GEO, [autoscaler(3)])) == 3
    assert facts.autoscaler_minimum(case(GEO, [autoscaler(None)])) == 1  # Kubernetes' default
    assert facts.autoscaler_minimum(case(GEO, [autoscaler(3, target="rate")])) == 0
    other_namespace = autoscaler(3)
    other_namespace["metadata"]["namespace"] = "test"
    assert facts.autoscaler_minimum(case(GEO, [other_namespace])) == 0


def test_autoscaler_minimum_with_two_autoscalers_or_an_unreadable_one():
    assert facts.autoscaler_minimum(case(GEO, [autoscaler(2), autoscaler(4, name="b")])) == 4
    assert facts.autoscaler_minimum(case(GEO, [autoscaler("2")])) is None


def test_rollout_unavailable():
    assert lookups.rollout_unavailable("Deployment", {}, 4) == 1  # the default 25% of 4
    # 25% of 1 rounds down to 0, but maxSurge 25% rounds up to 1: no pod goes down first.
    assert lookups.rollout_unavailable("Deployment", {}, 1) == 0
    zero = {"rollingUpdate": {"maxUnavailable": 0, "maxSurge": 0}}
    assert lookups.rollout_unavailable("Deployment", zero, 1) == 1  # Kubernetes takes 1 down anyway
    assert lookups.rollout_unavailable("Deployment", {"type": "Recreate"}, 3) == 3
    assert lookups.rollout_unavailable("ReplicaSet", {}, 1) is None
    assert lookups.rollout_unavailable("Deployment", None, 1) is None  # a strategy M3 couldn't read
    assert lookups.rollout_unavailable("Deployment", {"rollingUpdate": "odd"}, 1) is None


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
    assert lookups.strategy_after(obj, effect) == {"type": "Recreate"}
    assert obj["spec"]["strategy"] == ROLLING  # the snapshot itself is not changed
    more = changed("Deployment hr/geo", "spec.strategy.rollingUpdate.maxUnavailable", "25%", "100%")
    assert lookups.strategy_after(obj, more)["rollingUpdate"]["maxUnavailable"] == "100%"
    whole = changed("Deployment hr/geo", "spec.strategy", ROLLING, {"type": "Recreate"})
    assert lookups.strategy_after(obj, whole) == {"type": "Recreate"}


def test_strategy_after_without_strategy_changes_is_the_strategy_before():
    obj = deployment(strategy=ROLLING)
    assert lookups.strategy_after(obj, None) == ROLLING
    assert lookups.strategy_after(obj, {"object": "Deployment hr/geo", "action": "deleted"}) == ROLLING
    assert lookups.strategy_after(obj, changed("Deployment hr/geo", "spec.replicas", 1, 2)) == ROLLING


def test_strategy_after_is_unknown_when_the_path_is_not_in_the_snapshot():
    obj = deployment()  # no spec.strategy in the snapshot
    effect = changed("Deployment hr/geo", "spec.strategy.rollingUpdate.maxSurge", "25%", 0)
    assert lookups.strategy_after(obj, effect) is None


def test_ready_pods_count_only_ready_pods_of_the_workload():
    objects = GEO_APP + [pod("geo-1-b", ready=False), pod("rate-1-a", owner="rate-1")]
    effects = [{"object": "Pod hr/geo-1-a", "action": "deleted"}]
    assert facts.ready_before(case(GEO, objects, effects)) == 1
    assert facts.ready_deleted(case(GEO, objects, effects)) == 1


NEW_IMAGE = changed(GEO, "spec.template.spec.containers[0].image", "geo:1", "geo:2")


def three_pods(strategy):
    pods = [pod("geo-1-a"), pod("geo-1-b"), pod("geo-1-c")]
    return [deployment(replicas=3, strategy=strategy), replica_set(replicas=3)] + pods


def test_ready_during_a_rollout_goes_down_to_its_worst_moment():
    one_at_a_time = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1, "maxSurge": 0}}
    rolling = case(GEO, three_pods(one_at_a_time), [NEW_IMAGE])
    assert facts.max_unavailable(rolling) == 1
    assert facts.ready_during(rolling) == {"from": 2, "to": 3}
    recreate = case(GEO, three_pods({"type": "Recreate"}), [NEW_IMAGE])
    assert facts.max_unavailable(recreate) == 3
    assert facts.ready_during(recreate) == {"from": 0, "to": 3}


def test_ready_during_without_a_rollout_only_loses_the_deleted_pods():
    effects = [{"object": "Pod hr/geo-1-a", "action": "deleted"}]
    quiet = case(GEO, three_pods({"type": "Recreate"}), effects)
    assert facts.max_unavailable(quiet) == 0
    assert facts.ready_during(quiet) == {"from": 2, "to": 2}


def test_ready_during_an_unreadable_rollout_may_go_down_to_0():
    unreadable = case(GEO, three_pods({"rollingUpdate": "odd"}), [NEW_IMAGE])
    assert facts.max_unavailable(unreadable) is None
    assert facts.ready_during(unreadable) == {"from": 0, "to": 3}
    result = solve(request_for([NEW_IMAGE], three_pods({"rollingUpdate": "odd"}), 2000, Rules()))
    assert result["violated_invariants"] == ["I3 Deployment hr/geo"]
    assert result["missing_facts"] == ["Deployment hr/geo: max_unavailable"]


# ---- end to end: effects from the 17/12 live check -> facts -> Z3 ----


def solve_effects(effects, objects):
    return solve(request_for(effects, objects, 2000, Rules()))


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


def services_checked(effects, objects):
    """The Services M3 checks rules about "service" for."""
    keys = []
    for item in request_for(effects, objects, 2000, Rules())["cases"]:
        if item["for_each"] == "service":
            keys.append(item["object"])
    return keys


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
    assert "Service hr/geo: selected_ready_before" in result["missing_facts"]


def test_pointing_a_service_at_no_pod_is_sat_and_repairing_it_is_unsat():
    breaks = [changed("Service hr/geo", "spec.selector.io.app", "geo", "nope")]
    assert solve_effects(breaks, SERVED)["violated_invariants"] == ["I5 Service hr/geo"]
    objects = [labelled_pod(), service({"io.app": "nope"})]
    repairs = [changed("Service hr/geo", "spec.selector.io.app", "nope", "geo")]
    assert solve_effects(repairs, objects)["z3_result"] == "unsat"


def test_a_service_change_that_keeps_its_pods_needs_no_rule():
    effects = [changed("Service hr/geo", "metadata.labels", "(none)", {"team": "sre"})]
    assert services_checked(effects, SERVED) == []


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
    assert services_checked(effects, SERVED) == []
    assert solve_effects(effects, SERVED)["violated_invariants"] == ["I3 Deployment hr/geo"]


def test_a_service_in_another_namespace_is_not_affected():
    other = service({"io.app": "geo"})
    other["metadata"]["namespace"] = "shop"
    effects = [changed("Pod hr/geo-1-a", "metadata.labels.io.app", "geo", "(none)")]
    assert services_checked(effects, [labelled_pod(), other]) == []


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
        effects.append({"object": key_of(item), "action": "deleted"})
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


def test_rollout_unavailable_of_a_daemon_set():
    assert lookups.rollout_unavailable("DaemonSet", {}, 4) == 1
    assert lookups.rollout_unavailable("DaemonSet", {"type": "OnDelete"}, 4) == 0
    half = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": "30%"}}
    assert lookups.rollout_unavailable("DaemonSet", half, 4) == 2  # 1.2, rounded up
    assert lookups.rollout_unavailable("DaemonSet", {"rollingUpdate": "odd"}, 4) is None


def test_strategy_after_reads_a_daemon_set_s_update_strategy():
    obj = daemon_set(strategy={"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1}})
    effect = changed("DaemonSet hr/agent", "spec.updateStrategy.rollingUpdate.maxUnavailable", 1, "100%")
    assert lookups.strategy_after(obj, effect)["rollingUpdate"]["maxUnavailable"] == "100%"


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
