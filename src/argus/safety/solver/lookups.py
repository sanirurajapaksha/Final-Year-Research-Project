"""Helpers that read the snapshot and the effects list, for facts.py and request.py.

No rule uses these names: the words a rule may use are the functions in facts.py.
    by_key    every object before the command: {"Deployment hr/geo": the object}
    effect    what the command does to one object: created, changed (with its changes) or deleted
A helper returns None when M3 can't tell.
"""

import copy
import math
from datetime import datetime, timedelta

from argus.safety.effects.cluster_copy import key_of
from argus.safety.effects.effects import MISSING

# Kinds a pod uses by name.
USED_BY_PODS = ["ConfigMap", "Secret", "PersistentVolumeClaim", "ServiceAccount"]

# Pod phases that mean the pod has stopped for good.
FINISHED = ["Succeeded", "Failed"]

# Kubernetes' defaults for a Deployment's rolling update (Deployment docs).
DEFAULT_MAX_UNAVAILABLE = "25%"
DEFAULT_MAX_SURGE = "25%"

# A pod may be crashing again and again if a container restarted more often than this (the same number as
# M1's filter), and both its last run and its current one are shorter than this.
NORMAL_RESTARTS = 3
SHORT_RUN = timedelta(minutes=1)

# Pod template fields that decide on which nodes a DaemonSet's pods run.
PLACEMENT = ["nodeSelector", "affinity", "tolerations", "nodeName"]

# ---- reading one value ----


def split_key(key):
    """'Deployment hr/geo' -> ('Deployment', 'hr', 'geo'); 'Namespace /hr' -> ('Namespace', '', 'hr')."""
    kind, rest = key.split(" ", 1)
    namespace, name = rest.split("/", 1)
    return kind, namespace, name


def whole_number(value):
    """An integer as read from JSON, or None. True and False are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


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


# ---- pods and what they use ----


def running(pod):
    """The pod is not being deleted and has not stopped for good."""
    if "deletionTimestamp" in pod["metadata"]:
        return False
    return pod.get("status", {}).get("phase") not in FINISHED


def is_ready(pod):
    """The pod serves traffic: its Ready condition is True and it isn't being deleted."""
    if "deletionTimestamp" in pod["metadata"]:
        return False
    for condition in pod.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def may_be_crashing(pod, taken_at):
    """One look can't tell whether this pod is up: it restarted many times, its last run was short and its
    current one just began. A pod that crashes every few seconds looks the same as one that has just
    recovered. `taken_at` is the snapshot's time; without it, False."""
    if not taken_at:
        return False
    for container in pod.get("status", {}).get("containerStatuses", []):
        began = container.get("state", {}).get("running", {}).get("startedAt")
        last = container.get("lastState", {}).get("terminated", {})
        if container.get("restartCount", 0) <= NORMAL_RESTARTS or not began or not last.get("startedAt"):
            continue
        last_run = time_between(last["startedAt"], last["finishedAt"])
        this_run = time_between(began, taken_at)
        if last_run < SHORT_RUN and this_run < SHORT_RUN:
            return True
    return False


def time_between(start, end):
    """The time between two Kubernetes times such as 2027-01-02T10:00:00Z."""
    return datetime.fromisoformat(end) - datetime.fromisoformat(start)


def as_not_ready(pod):
    """A copy of the pod that says it isn't ready."""
    pod = copy.deepcopy(pod)
    for condition in pod["status"].get("conditions", []):
        if condition.get("type") == "Ready":
            condition["status"] = "False"
    return pod


def running_pods(namespace, by_key):
    """The keys of the namespace's running pods, before the command."""
    found = []
    for key in by_key:
        obj = by_key[key]
        if obj["kind"] == "Pod" and obj["metadata"]["namespace"] == namespace and running(obj):
            found.append(key)
    return found


def count_ready(pods, by_key):
    """How many of these pods (keys) are ready. None stays None: M3 can't tell."""
    if pods is None:
        return None
    count = 0
    for pod_key in pods:
        if is_ready(by_key[pod_key]):
            count = count + 1
    return count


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


def users_of_volume(key, by_key, deleted):
    """The running pods that use a PersistentVolume, through the claim (PVC) it is bound to."""
    claim = by_key[key]["spec"].get("claimRef")
    if claim is None:
        return []
    return users_of("PersistentVolumeClaim " + claim["namespace"] + "/" + claim["name"], by_key, deleted)


# ---- workloads ----


def object_of(key, by_key, effect):
    """The object before the command, or the new object if the command creates it."""
    if key in by_key:
        return by_key[key]
    if effect is None:
        return None
    return effect.get("body")


def is_workload(obj):
    """An object that runs copies of a pod: a number of them (Deployment, StatefulSet, ReplicaSet, ...)
    or one on each node (DaemonSet)."""
    spec = obj.get("spec", {})
    return "template" in spec and ("replicas" in spec or obj["kind"] == "DaemonSet")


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


def pods_wanted(obj):
    """How many pods the workload should have now, or None if M3 can't read it."""
    if obj["kind"] == "Pod":
        return 1
    if obj["kind"] == "DaemonSet":
        return whole_number(obj.get("status", {}).get("desiredNumberScheduled"))
    return whole_number(obj["spec"].get("replicas"))


def new_pods_wanted(obj, by_key):
    """How many pods a new workload will have. A DaemonSet: at most one on each node."""
    if obj["kind"] != "DaemonSet":
        return pods_wanted(obj)
    nodes = 0
    for key in by_key:
        if by_key[key]["kind"] == "Node":
            nodes = nodes + 1
    return {"from": 0, "to": nodes}


def ready_pods(key, by_key):
    """The keys of the workload's ready pods, before the command."""
    ready = []
    for pod_key in by_key:
        pod = by_key[pod_key]
        if pod["kind"] != "Pod" or not is_ready(pod):
            continue
        if pod_key == key or key in owners(pod, by_key):
            ready.append(pod_key)
    return ready


def template_changed(effect):
    """The pod template changes, so the workload replaces its pods (a rollout)."""
    if effect is None or effect["action"] != "changed":
        return False
    for change in effect["changes"]:
        if change["field"] == "spec.template" or change["field"].startswith("spec.template."):
            return True
    return False


def placement_changed(effect):
    """The command changes on which nodes the workload's pods may run."""
    if effect is None or effect["action"] != "changed":
        return False
    for change in effect["changes"]:
        for name in PLACEMENT:
            if change["field"].startswith("spec.template.spec." + name):
                return True
    return False


# ---- the minimum ----


def min_replicas(obj, before, by_key, rules):
    """The workload's minimum and where it comes from. None (unknown) if M3 can't tell.

    The user's number in the rules file replaces the default for a workload without a
    PodDisruptionBudget. With one, the larger of the two counts, so the file can't weaken it.
    A number for a Deployment also counts for its ReplicaSets, which are deleted with it.
    """
    minimum, minimum_from, has_budget = cluster_minimum(obj, before, by_key)
    users = None
    for key in [key_of(obj)] + owners(obj, by_key):
        if users is None:
            users = rules.minimum_pods.get(key.split(" ", 1)[1])
    if users is None or (has_budget and (minimum is None or minimum >= users)):
        return minimum, minimum_from
    return users, "the rules file"


def cluster_minimum(obj, before, by_key):
    """The minimum the cluster itself gives: (minimum or None, where from, a PDB selects its pods).

    From the one PodDisruptionBudget that selects its pods: minAvailable, a percentage rounded up
    (Kubernetes docs, "Specifying a Disruption Budget"). With no PDB: 1 if it runs pods now, else 0
    (decided 18/12). Unknown: several PDBs, a PDB without minAvailable, or a selector M3 doesn't read.
    """
    namespace = obj["metadata"].get("namespace", "")
    if obj["kind"] == "Pod":
        labels = obj["metadata"].get("labels", {})
    else:
        labels = obj["spec"]["template"].get("metadata", {}).get("labels", {})
    matching = []
    for key in sorted(by_key):
        pdb = by_key[key]
        if pdb["kind"] != "PodDisruptionBudget" or pdb["metadata"].get("namespace") != namespace:
            continue
        chosen = selects(pdb["spec"].get("selector"), labels)
        if chosen is None:
            return None, key + " uses matchExpressions, which M3 doesn't read", True
        if chosen:
            matching.append(key)

    if len(matching) == 0:
        if before is None:
            return None, "no PodDisruptionBudget, and spec.replicas is unreadable", False
        if before >= 1:
            return 1, "no PodDisruptionBudget: 1, because it runs pods", False
        return 0, "no PodDisruptionBudget, and it runs no pods", False
    if len(matching) > 1:
        return None, "more than one PodDisruptionBudget selects its pods: " + ", ".join(matching), True

    value = by_key[matching[0]]["spec"].get("minAvailable")
    text = matching[0] + " minAvailable " + str(value)
    if isinstance(value, str) and value.endswith("%") and value[:-1].isdigit():
        if before is None:
            return None, text + ", and spec.replicas is unreadable", True
        return math.ceil(before * int(value[:-1]) / 100), text, True
    if whole_number(value) is None:
        return None, matching[0] + " sets no minAvailable M3 can read", True
    return value, text, True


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


# ---- rollouts ----


def strategy_after(obj, effect):
    """spec.strategy (spec.updateStrategy of a DaemonSet) after the command, or None if M3 can't tell.

    Starts from the strategy in the snapshot and applies the command's changes under it,
    so a command that switches to Recreate and changes the pod template is read as Recreate.
    """
    name = "strategy"
    if obj["kind"] == "DaemonSet":
        name = "updateStrategy"
    strategy = copy.deepcopy(obj["spec"].get(name, {}))
    if effect is None or effect["action"] != "changed":
        return strategy
    for change in effect["changes"]:
        field = change["field"]
        if field == "spec." + name:
            strategy = copy.deepcopy(change["after"])
        elif field.startswith("spec." + name + "."):
            parts = field[len("spec." + name + ".") :].split(".")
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


def rollout_unavailable(kind, strategy, replicas):
    """How many pods a rollout may take down at once, or None if M3 can't tell.

    Only Deployments and DaemonSets are read (other kinds: None, so Z3 takes the worst case).
    Deployment: Recreate stops every pod. RollingUpdate: maxUnavailable rounded down, maxSurge rounded
    up; if both come to 0, Kubernetes takes one pod down anyway (ResolveFenceposts in the deployment
    controller). DaemonSet: see daemon_set_unavailable.
    """
    if kind == "DaemonSet" and isinstance(strategy, dict):
        return daemon_set_unavailable(strategy, replicas)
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


def daemon_set_unavailable(strategy, replicas):
    """OnDelete replaces no pod by itself. RollingUpdate: maxUnavailable, 1 by default, a percentage
    rounded up (Kubernetes API reference, RollingUpdateDaemonSet)."""
    if strategy.get("type") == "OnDelete":
        return 0
    rolling = strategy.get("rollingUpdate", {})
    if not isinstance(rolling, dict):
        return None
    return pods_from(rolling.get("maxUnavailable", 1), replicas, True)


# ---- Services ----


def pods_selected_before(key, by_key):
    """The keys of the running pods a Service selects before the command: none if the command creates it.
    None if it has no selector: its addresses are then set by hand, and M3 can't count them."""
    if key not in by_key:
        return []
    selector = by_key[key]["spec"].get("selector", {})
    if not selector:
        return None
    selected = []
    for pod_key in running_pods(by_key[key]["metadata"]["namespace"], by_key):
        if matches(selector, by_key[pod_key]["metadata"].get("labels", {})):
            selected.append(pod_key)
    return selected


def pods_selected_after(key, by_key, by_effect):
    """The same after the command: none if it deletes the Service. None (M3 can't count them) if the
    Service had no selector and still has none."""
    effect = by_effect.get(key)
    service = object_of(key, by_key, effect)
    before = service["spec"].get("selector", {})
    after = map_after(before, effect, "spec.selector")
    if effect is not None and effect["action"] == "deleted":
        return []
    if not before and not after:
        return None
    selected = []
    for pod_key in running_pods(service["metadata"]["namespace"], by_key):
        if gone_for_good(pod_key, by_key, by_effect):
            continue
        if matches(after, pod_labels_after(pod_key, by_key, by_effect)):
            selected.append(pod_key)
    return selected


def matches(selector, labels):
    """A Service selects the pods that carry every label in its selector; an empty one selects none."""
    if not selector:
        return False
    for name in selector:
        if labels.get(name) != selector[name]:
            return False
    return True


def gone_for_good(pod_key, by_key, by_effect):
    """The command deletes a pod that nothing owns. An owner starts a new pod with the same labels;
    whether enough pods stay ready until then is I3's question, not I5's."""
    effect = by_effect.get(pod_key)
    if effect is None or effect["action"] != "deleted":
        return False
    return not by_key[pod_key]["metadata"].get("ownerReferences")


def pod_labels_after(pod_key, by_key, by_effect):
    """The pod's labels after the command: changed on the pod itself, or in the pod template of a
    workload above it (the rollout's new pods carry them)."""
    pod = by_key[pod_key]
    labels = map_after(pod["metadata"].get("labels", {}), by_effect.get(pod_key), "metadata.labels")
    for owner in owners(pod, by_key):
        labels = map_after(labels, by_effect.get(owner), "spec.template.metadata.labels")
    return labels


def map_after(values, effect, field):
    """A map of names to texts (labels, a selector) after the command. `field` is where it is in the
    object. A name may contain dots, so everything after `field` is the name."""
    result = dict(values)
    if effect is None or effect["action"] != "changed":
        return result
    for change in effect["changes"]:
        if change["field"] == field:
            result = {}
            if change["after"] != MISSING:
                result = dict(change["after"])
        elif change["field"].startswith(field + "."):
            name = change["field"][len(field) + 1 :]
            if change["after"] == MISSING:
                result.pop(name, None)
            else:
                result[name] = change["after"]
    return result
