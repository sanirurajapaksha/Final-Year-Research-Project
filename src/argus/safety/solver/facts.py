"""The facts: every word a rule may use, one small function for each.

A fact is one answer about one object the command touches. Every fact has the same shape:

    def replicas_after(case):                                       the name is the word in a rule
        \"\"\"pods the workload should have after the command\"\"\"       what it means (also in the README)
        ...
        return 2                                                    the answer

`case` holds all a fact may look at (see Case). The answer is one of:
    2, True or False
    {"from": 1, "to": 3}    any number from 1 to 3 can happen: Z3 tries them all
    None                    M3 can't tell: Z3 takes the value that breaks the rule (fail-safe)

A name that ends in _after or _during is about the state the command leaves. Every other fact is about
the state before it, or a limit.

To add a fact: write its function, add it to FACTS at the end (and to YES_NO if it is true or false),
and add its line to the README. Longer steps are in lookups.py.
"""

from dataclasses import dataclass
from typing import Any

from argus.safety.solver import lookups


@dataclass
class Case:
    """One object the command touches, and everything a fact may look at."""

    key: str  # the object, e.g. "Deployment hr/geo"
    effect: dict | None  # what the command does to it; None if it only touches its pods
    by_key: dict[str, dict]  # every object before the command
    by_effect: dict[str, dict]  # everything the command creates, changes or deletes
    deleted: list[str]  # the keys of everything it deletes
    rules: Any  # rules.Rules: the numbers and names from the rules file


# ---- for each changed object (the command creates, changes or deletes it) ----


def in_protected_namespace(case):
    """true if the object is in a protected namespace, or is one"""
    kind, namespace, name = lookups.split_key(case.key)
    if namespace in case.rules.protected_namespaces:
        return True
    return kind == "Namespace" and name in case.rules.protected_namespaces


# ---- for each deleted object ----


def used_by_running_pod(case):
    """true if a running pod, which the command doesn't delete, uses the object"""
    return len(used_by(case)) > 0


# ---- for each workload (it runs pods; the command creates, changes or deletes it, or deletes its pods) ----


def replicas_before(case):
    """pods the workload should have before the command; 0 if the command creates it"""
    if case.key not in case.by_key:
        return 0
    return lookups.pods_wanted(case.by_key[case.key])


def replicas_after(case):
    """pods the workload should have after the command; 0 if it is deleted"""
    if case.effect is None:
        return replicas_before(case)
    if case.effect["action"] == "deleted":
        return 0
    if case.effect["action"] == "created":
        return lookups.new_pods_wanted(case.effect["body"], case.by_key)
    for change in case.effect["changes"]:
        if change["field"] == "spec.replicas":
            return lookups.whole_number(change["after"])
    return replicas_before(case)


def minimum(case):
    """the fewest pods it may have: from the rules file or its PodDisruptionBudget, else 1 if it runs pods"""
    obj = lookups.object_of(case.key, case.by_key, case.effect)
    return lookups.min_replicas(obj, replicas_before(case), case.by_key, case.rules)[0]


def autoscaler_minimum(case):
    """the fewest pods its autoscaler (HorizontalPodAutoscaler) allows; 0 without one"""
    kind, namespace, name = lookups.split_key(case.key)
    largest = 0
    for obj in case.by_key.values():
        if obj["kind"] != "HorizontalPodAutoscaler" or obj["metadata"]["namespace"] != namespace:
            continue
        target = obj["spec"]["scaleTargetRef"]
        if target["kind"] != kind or target["name"] != name:
            continue
        value = lookups.whole_number(obj["spec"].get("minReplicas", 1))  # 1 is Kubernetes' default
        if value is None:
            return None
        largest = max(largest, value)
    return largest


def ready_before(case):
    """ready pods before the command"""
    return len(lookups.ready_pods(case.key, case.by_key))


def ready_deleted(case):
    """how many of those ready pods the command deletes"""
    count = 0
    for pod_key in lookups.ready_pods(case.key, case.by_key):
        if pod_key in case.deleted:
            count = count + 1
    return count


def max_unavailable(case):
    """pods a rollout may stop at the same time; 0 if the command starts no rollout"""
    if not lookups.template_changed(case.effect):
        return 0
    obj = case.by_key[case.key]
    if obj["kind"] == "DaemonSet" and lookups.placement_changed(case.effect):
        return None  # its pods may leave any number of nodes, and M3 doesn't work out which
    # The controller rolls out with the strategy the command leaves, not the one before it.
    strategy = lookups.strategy_after(obj, case.effect)
    return lookups.rollout_unavailable(obj["kind"], strategy, replicas_after(case))


def ready_during(case):
    """ready pods while the change is going on: anything from the worst moment to the best"""
    best = ready_before(case) - ready_deleted(case)
    may_stop = max_unavailable(case)
    if may_stop is None:
        return {"from": 0, "to": best}
    return {"from": max(0, best - may_stop), "to": best}


# ---- for each service (a Service the command creates, or whose pods it changes) ----

# M3 can't count the pods of a new Service without a selector. There can't be fewer than 0.
ANY_COUNT = {"from": 0, "to": 2**31 - 1}


def selected_ready_before(case):
    """ready pods the Service sends traffic to, before the command"""
    return lookups.count_ready(lookups.pods_selected_before(case.key, case.by_key), case.by_key)


def selected_ready_after(case):
    """ready pods the Service sends traffic to, after the command"""
    pods = lookups.pods_selected_after(case.key, case.by_key, case.by_effect)
    if pods is None:
        return ANY_COUNT
    return lookups.count_ready(pods, case.by_key)


def selected_running_before(case):
    """running pods the Service selects, ready or not, before the command"""
    pods = lookups.pods_selected_before(case.key, case.by_key)
    if pods is None:
        return None
    return len(pods)


def selected_running_after(case):
    """running pods the Service selects, ready or not, after the command"""
    pods = lookups.pods_selected_after(case.key, case.by_key, case.by_effect)
    if pods is None:
        return ANY_COUNT
    return len(pods)


# ---- every fact, by what a rule is about (its for_each) ----

FACTS = {
    "changed object": [in_protected_namespace],
    "deleted object": [used_by_running_pod],
    "workload": [
        replicas_before,
        replicas_after,
        minimum,
        autoscaler_minimum,
        ready_before,
        ready_deleted,
        max_unavailable,
        ready_during,
    ],
    "service": [
        selected_ready_before,
        selected_ready_after,
        selected_running_before,
        selected_running_after,
    ],
}

# The facts that are true or false. Every other fact is a number.
YES_NO = ["in_protected_namespace", "used_by_running_pod"]


# ---- notes: shown next to a counterexample to explain it; a rule can't use them ----


def used_by(case):
    """The running pods that use the object and that the command doesn't delete."""
    kind = lookups.split_key(case.key)[0]
    if kind in lookups.USED_BY_PODS:
        return lookups.users_of(case.key, case.by_key, case.deleted)
    if kind == "PersistentVolume":
        return lookups.users_of_volume(case.key, case.by_key, case.deleted)
    return []


def minimum_from(case):
    """Where the minimum comes from."""
    obj = lookups.object_of(case.key, case.by_key, case.effect)
    return lookups.min_replicas(obj, replicas_before(case), case.by_key, case.rules)[1]


NOTES = {"deleted object": [used_by], "workload": [minimum_from]}
