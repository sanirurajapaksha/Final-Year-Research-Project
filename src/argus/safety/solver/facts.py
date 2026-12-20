"""Step 2a: the facts each rule needs, read from the effects list and the snapshot (plan v5, step 2).

    request_for(effects, objects, timeout_ms) -> the request for the solver worker (compiler.solve)

Rules are added only for the objects the command touches (M3_flow.md §3.2):
    every touched object                          I2  nothing changes in a protected namespace
    a deleted ConfigMap, Secret, PVC or           I4  nothing a running pod uses is deleted
      ServiceAccount
    a touched workload: an object with            I1  minimum replicas, and a valid replica count
      spec.replicas that is changed or deleted,   I3  minimum ready pods while pods go down
      or the owner of a deleted pod

This is plain Python on JSON. Z3 sees only the numbers and true/false values it returns.
A value M3 can't read is None: Z3 then picks the worst value for it (fail-safe).
"""

import copy
import math

from argus.safety.effects.cluster_copy import key_of
from argus.safety.effects.effects import MISSING
from argus.safety.policy import PROTECTED_NAMESPACES

# Kinds a pod uses by name (I4).
USED_BY_PODS = ["ConfigMap", "Secret", "PersistentVolumeClaim", "ServiceAccount"]

# Pod phases that mean the pod has stopped for good.
FINISHED = ["Succeeded", "Failed"]

# Kubernetes' defaults for a Deployment's rolling update (Deployment docs).
DEFAULT_MAX_UNAVAILABLE = "25%"
DEFAULT_MAX_SURGE = "25%"


def request_for(effects, objects, timeout_ms):
    """The solver request for one command: its effects list, and the snapshot's objects (S0)."""
    by_key = {}
    for obj in objects:
        by_key[key_of(obj)] = obj
    by_effect = {}
    deleted = []
    for effect in effects:
        by_effect[effect["object"]] = effect
        if effect["action"] == "deleted":
            deleted.append(effect["object"])

    request = {"touched": [], "used": [], "workloads": [], "timeout_ms": timeout_ms}
    for effect in effects:
        key = effect["object"]
        request["touched"].append({"object": key, "protected": in_protected_namespace(key)})
    for key in deleted:
        if split_key(key)[0] in USED_BY_PODS:
            request["used"].append({"object": key, "used_by": users_of(key, by_key, deleted)})
    for key in touched_workloads(effects, by_key):
        request["workloads"].append(workload_facts(key, by_key, by_effect.get(key), deleted))
    return request


def split_key(key):
    """'Deployment hr/geo' -> ('Deployment', 'hr', 'geo'); 'Namespace /hr' -> ('Namespace', '', 'hr')."""
    kind, rest = key.split(" ", 1)
    namespace, name = rest.split("/", 1)
    return kind, namespace, name


def in_protected_namespace(key):
    """I2's fact: the object is in a protected namespace, or is one."""
    kind, namespace, name = split_key(key)
    if namespace in PROTECTED_NAMESPACES:
        return True
    return kind == "Namespace" and name in PROTECTED_NAMESPACES


# ---- I4: what running pods use ----


def users_of(key, by_key, deleted):
    """The running pods that use `key` and are still there after the command."""
    namespace = split_key(key)[1]
    users = []
    for pod_key in sorted(by_key):
        pod = by_key[pod_key]
        if pod["kind"] != "Pod" or pod["metadata"].get("namespace") != namespace:
            continue
        if pod_key in deleted or not running(pod):
            continue
        if key in uses(pod):
            users.append(pod_key)
    return users


def running(pod):
    """The pod is not being deleted and has not stopped for good."""
    if "deletionTimestamp" in pod["metadata"]:
        return False
    return pod.get("status", {}).get("phase") not in FINISHED


def uses(pod):
    """Keys of the ConfigMaps, Secrets, PVCs and ServiceAccount a pod uses by name."""
    namespace = pod["metadata"]["namespace"]
    spec = pod["spec"]
    found = []
    add(found, "ServiceAccount", namespace, spec.get("serviceAccountName", "default"))
    for ref in spec.get("imagePullSecrets", []):
        add(found, "Secret", namespace, ref.get("name"))
    for volume in spec.get("volumes", []):
        claim = volume.get("persistentVolumeClaim", {})
        add(found, "PersistentVolumeClaim", namespace, claim.get("claimName"))
        add(found, "ConfigMap", namespace, volume.get("configMap", {}).get("name"))
        add(found, "Secret", namespace, volume.get("secret", {}).get("secretName"))
        for source in volume.get("projected", {}).get("sources", []):
            add(found, "ConfigMap", namespace, source.get("configMap", {}).get("name"))
            add(found, "Secret", namespace, source.get("secret", {}).get("name"))
    containers = spec.get("containers", []) + spec.get("initContainers", [])
    for container in containers:
        for item in container.get("envFrom", []):
            add(found, "ConfigMap", namespace, item.get("configMapRef", {}).get("name"))
            add(found, "Secret", namespace, item.get("secretRef", {}).get("name"))
        for item in container.get("env", []):
            source = item.get("valueFrom", {})
            add(found, "ConfigMap", namespace, source.get("configMapKeyRef", {}).get("name"))
            add(found, "Secret", namespace, source.get("secretKeyRef", {}).get("name"))
    return found


def add(found, kind, namespace, name):
    if name:
        found.append(kind + " " + namespace + "/" + name)


# ---- I1 and I3: workloads ----


def is_workload(obj):
    """An object that runs a number of copies of a pod: Deployment, StatefulSet, ReplicaSet, ..."""
    spec = obj.get("spec", {})
    return "replicas" in spec and "template" in spec


def touched_workloads(effects, by_key):
    """Workloads the command changes or deletes, and the top workload above each deleted pod."""
    keys = []
    for effect in effects:
        obj = by_key.get(effect["object"])
        if obj is not None and effect["action"] != "created" and is_workload(obj):
            add_once(keys, effect["object"])
    for effect in effects:
        obj = by_key.get(effect["object"])
        if obj is None or obj["kind"] != "Pod" or effect["action"] != "deleted":
            continue
        top = ""
        for owner in owners(obj, by_key):
            if is_workload(by_key[owner]):
                top = owner
        if top != "":
            add_once(keys, top)
    return keys


def add_once(keys, key):
    if key not in keys:
        keys.append(key)


def owners(obj, by_key):
    """The chain of owners above an object, nearest first (a pod -> its ReplicaSet -> its Deployment)."""
    chain = []
    current = obj
    while True:
        parent = owner_of(current, by_key)
        if parent == "" or parent in chain:
            return chain
        chain.append(parent)
        current = by_key[parent]


def owner_of(obj, by_key):
    """The key of the object's owner in the snapshot, or "". Owners of pods are in the pod's namespace."""
    namespace = obj["metadata"].get("namespace", "")
    for ref in obj["metadata"].get("ownerReferences", []):
        key = ref["kind"] + " " + namespace + "/" + ref["name"]
        if key in by_key:
            return key
    return ""


def workload_facts(key, by_key, effect, deleted):
    """I1's and I3's facts for one workload. `effect` is None when only its pods are deleted."""
    obj = by_key[key]
    before = whole_number(obj["spec"].get("replicas"))
    after = replicas_after(effect, before)
    minimum, minimum_from = min_replicas(obj, before, by_key)
    ready, ready_deleted = ready_pods(key, by_key, deleted)
    return {
        "object": key,
        "replicas_before": before,
        "replicas_after": after,
        "min_replicas": minimum,
        "min_from": minimum_from,
        "ready_before": ready,
        "ready_deleted": ready_deleted,
        "template_changed": template_changed(effect),
        # The controller rolls out with the strategy the command leaves, not the one before it.
        "max_unavailable": max_unavailable(obj["kind"], strategy_after(obj, effect), after),
    }


def whole_number(value):
    """An integer as read from JSON, or None. True and False are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def replicas_after(effect, before):
    """spec.replicas after the command: 0 if the workload is deleted; None if M3 can't read it."""
    if effect is None:
        return before
    if effect["action"] == "deleted":
        return 0
    for change in effect.get("changes", []):
        if change["field"] == "spec.replicas":
            return whole_number(change["after"])
    return before


def template_changed(effect):
    """The pod template changes, so the workload replaces its pods (a rollout)."""
    if effect is None or effect["action"] != "changed":
        return False
    for change in effect["changes"]:
        if change["field"] == "spec.template" or change["field"].startswith("spec.template."):
            return True
    return False


def min_replicas(obj, before, by_key):
    """The workload's minimum and where it comes from. None (unknown) if M3 can't tell.

    From the one PodDisruptionBudget that selects its pods: minAvailable, a percentage rounded up
    (Kubernetes docs, "Specifying a Disruption Budget"). With no PDB: 1 if it runs pods now, else 0
    (decided 18/12). Unknown: several PDBs, a PDB without minAvailable, or a selector M3 doesn't read.
    """
    namespace = obj["metadata"].get("namespace", "")
    labels = obj["spec"]["template"].get("metadata", {}).get("labels", {})
    matching = []
    for key in sorted(by_key):
        pdb = by_key[key]
        if pdb["kind"] != "PodDisruptionBudget" or pdb["metadata"].get("namespace") != namespace:
            continue
        chosen = selects(pdb["spec"].get("selector"), labels)
        if chosen is None:
            return None, key + " uses matchExpressions, which M3 doesn't read"
        if chosen:
            matching.append(key)

    if len(matching) == 0:
        if before is None:
            return None, "no PodDisruptionBudget, and spec.replicas is unreadable"
        if before >= 1:
            return 1, "no PodDisruptionBudget: 1, because it runs pods"
        return 0, "no PodDisruptionBudget, and it runs no pods"
    if len(matching) > 1:
        return None, "more than one PodDisruptionBudget selects its pods: " + ", ".join(matching)

    value = by_key[matching[0]]["spec"].get("minAvailable")
    text = matching[0] + " minAvailable " + str(value)
    if isinstance(value, str) and value.endswith("%") and value[:-1].isdigit():
        if before is None:
            return None, text + ", and spec.replicas is unreadable"
        return math.ceil(before * int(value[:-1]) / 100), text
    if whole_number(value) is None:
        return None, matching[0] + " sets no minAvailable M3 can read"
    return value, text


def selects(selector, labels):
    """True if a PDB selector picks pods with these labels, False if not, None if M3 can't tell.

    policy/v1: a missing (null) selector picks no pods; an empty one ({}) picks every pod
    (Kubernetes API reference, PodDisruptionBudgetSpec).
    """
    if selector is None:
        return False
    # matchLabels and matchExpressions must both hold, so one wrong label is enough for False.
    for key, value in selector.get("matchLabels", {}).items():
        if labels.get(key) != value:
            return False
    if selector.get("matchExpressions"):
        return None
    return True


def ready_pods(key, by_key, deleted):
    """(ready pods of the workload now, how many of them the command deletes)."""
    ready = 0
    ready_deleted = 0
    for pod_key in by_key:
        pod = by_key[pod_key]
        if pod["kind"] != "Pod" or not is_ready(pod):
            continue
        if key not in owners(pod, by_key):
            continue
        ready = ready + 1
        if pod_key in deleted:
            ready_deleted = ready_deleted + 1
    return ready, ready_deleted


def is_ready(pod):
    """The pod serves traffic: its Ready condition is True and it isn't being deleted."""
    if "deletionTimestamp" in pod["metadata"]:
        return False
    for condition in pod.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def strategy_after(obj, effect):
    """spec.strategy after the command, or None if M3 can't tell.

    Starts from the strategy in the snapshot and applies the command's changes under spec.strategy,
    so a command that switches to Recreate and changes the pod template is read as Recreate.
    """
    strategy = copy.deepcopy(obj["spec"].get("strategy", {}))
    if effect is None or effect["action"] != "changed":
        return strategy
    for change in effect["changes"]:
        field = change["field"]
        if field == "spec.strategy":
            strategy = copy.deepcopy(change["after"])
        elif field.startswith("spec.strategy."):
            parts = field[len("spec.strategy.") :].split(".")
            strategy = set_field(strategy, parts, change["after"])
    if strategy == MISSING:
        return {}  # the API server fills in the default strategy
    return strategy


def set_field(target, parts, value):
    """Set target[parts[0]][parts[1]]... to value (MISSING removes it).

    Returns target, or None if the path isn't in it. The effects list names a nested field only
    when that path exists before and after, so a missing path means M3 can't tell.
    """
    node = target
    for part in parts[:-1]:
        if not isinstance(node, dict) or not isinstance(node.get(part), dict):
            return None
        node = node[part]
    if not isinstance(node, dict):
        return None
    if value == MISSING:
        node.pop(parts[-1], None)
    else:
        node[parts[-1]] = value
    return target


def max_unavailable(kind, strategy, replicas):
    """How many pods a Deployment's rollout may take down at once, or None if M3 can't tell.

    Only Deployments are read (other kinds: None, so Z3 takes the worst case). Recreate stops every
    pod. RollingUpdate: maxUnavailable rounded down, maxSurge rounded up; if both come to 0,
    Kubernetes takes one pod down anyway (ResolveFenceposts in the deployment controller).
    """
    if kind != "Deployment" or not isinstance(strategy, dict):
        return None
    if strategy.get("type") == "Recreate":
        return replicas
    rolling = strategy.get("rollingUpdate", {})
    if not isinstance(rolling, dict):
        return None
    unavailable = pods_from(rolling.get("maxUnavailable", DEFAULT_MAX_UNAVAILABLE), replicas, False)
    surge = pods_from(rolling.get("maxSurge", DEFAULT_MAX_SURGE), replicas, True)
    if unavailable == 0 and surge == 0:
        return 1
    if unavailable == 0 and surge is None:
        return 1  # an unknown maxSurge counts as 0, the unsafe case
    return unavailable


def pods_from(value, replicas, round_up):
    """A number of pods, or a percentage of `replicas`; None if M3 can't tell."""
    if isinstance(value, str) and value.endswith("%") and value[:-1].isdigit():
        if replicas is None or int(value[:-1]) > 100:
            return None
        pods = replicas * int(value[:-1]) / 100
        if round_up:
            return math.ceil(pods)
        return math.floor(pods)
    number = whole_number(value)
    if number is None or number < 0:
        return None
    return number
