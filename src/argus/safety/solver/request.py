"""Step 2a: what Z3 is asked about one command. The objects it touches, their facts, and the rules.

    request_for(effects, objects, timeout_ms, rules) -> the request for the solver worker (compiler.solve)

A rule is checked only for the objects the command touches, by the rule's for_each:
    changed object    everything the command creates, changes or deletes
    deleted object    everything it deletes
    workload          a Deployment, DaemonSet or other object that runs pods, created, changed or deleted;
                      the owner of a deleted pod; a deleted pod that nothing owns
    service           a Service the command creates, or one that selects other pods, or fewer or more,
                      after the command

This is plain Python on JSON. Z3 sees only the numbers and true/false values the facts return.
"""

from argus.safety.effects.cluster_copy import key_of
from argus.safety.solver import facts, lookups

# The resource types the facts count. If M3 can't read one, its facts would see "none" where there may be
# some.
COUNTED = [
    "pods",
    "services",
    "replicationcontrollers",
    "deployments.apps",
    "replicasets.apps",
    "statefulsets.apps",
    "daemonsets.apps",
    "poddisruptionbudgets.policy",
    "horizontalpodautoscalers.autoscaling",
]


def not_counted(unread):
    """The resource types the facts need and the snapshot couldn't read. If there is one, M3 must block."""
    names = []
    for name in COUNTED:
        if name in unread:
            names.append(name)
    return names


def with_doubtful_pods_down(objects, taken_at):
    """(the same objects, but the pods that may be crashing count as not ready; the keys of those pods)."""
    changed = []
    doubtful = []
    for obj in objects:
        if obj["kind"] == "Pod" and lookups.is_ready(obj) and lookups.may_be_crashing(obj, taken_at):
            doubtful.append(key_of(obj))
            obj = lookups.as_not_ready(obj)
        changed.append(obj)
    return changed, doubtful


def request_for(effects, objects, timeout_ms, rules):
    """The solver request for one command: its effects list, the snapshot's objects and the rules."""
    by_key = {}
    for obj in objects:
        by_key[key_of(obj)] = obj
    by_effect = {}
    deleted = []
    for effect in effects:
        by_effect[effect["object"]] = effect
        if effect["action"] == "deleted":
            deleted.append(effect["object"])

    touched = {
        "changed object": list(by_effect),
        "deleted object": deleted,
        "workload": touched_workloads(effects, by_key),
        "service": touched_services(by_key, by_effect),
    }
    cases = []
    for for_each in touched:
        for key in touched[for_each]:
            case = facts.Case(key, by_effect.get(key), by_key, by_effect, deleted, rules)
            item = {"object": key, "for_each": for_each, "created": key not in by_key}
            item["facts"] = answers(facts.FACTS[for_each], case)
            item["notes"] = answers(facts.NOTES.get(for_each, []), case)
            cases.append(item)
    return {"cases": cases, "rules": rules.in_use(), "timeout_ms": timeout_ms}


def answers(functions, case):
    """Ask each fact about the case: {the fact's name: its answer}."""
    result = {}
    for function in functions:
        result[function.__name__] = function(case)
    return result


def touched_workloads(effects, by_key):
    """Workloads the command creates, changes or deletes, and the top workload above each deleted pod.
    A deleted running pod that nothing owns counts as a workload itself: nothing starts it again."""
    keys = []
    for effect in effects:
        obj = lookups.object_of(effect["object"], by_key, effect)
        if obj is not None and lookups.is_workload(obj):
            add_once(keys, effect["object"])
    for effect in effects:
        obj = by_key.get(effect["object"])
        if obj is None or obj["kind"] != "Pod" or effect["action"] != "deleted":
            continue
        top = ""
        for owner in lookups.owners(obj, by_key):
            if lookups.is_workload(by_key[owner]):
                top = owner
        if top != "":
            add_once(keys, top)
        elif not obj["metadata"].get("ownerReferences") and lookups.running(obj):
            add_once(keys, effect["object"])
    return keys


def add_once(keys, key):
    if key not in keys:
        keys.append(key)


def touched_services(by_key, by_effect):
    """Services the command creates, or whose number of selected pods, or of ready ones, it changes."""
    keys = []
    for key in by_effect:
        if key.startswith("Service ") and key not in by_key:
            keys.append(key)
    for key in by_key:
        if by_key[key]["kind"] != "Service":
            continue
        before = lookups.pods_selected_before(key, by_key)
        after = lookups.pods_selected_after(key, by_key, by_effect)
        if before is None and after is None:
            continue
        if before is None or len(before) != len(after):
            keys.append(key)
        elif lookups.count_ready(before, by_key) != lookups.count_ready(after, by_key):
            keys.append(key)
    return keys
