"""REPAIRS step of the sweep: the write that undoes what the sweep saw, built from the cluster's own values.

The sweep knows the exact facts behind a problem: the taint on the node, the replica count a deployment
was set up with, the pod bound to a node that is gone. So the command is built by code from those facts,
and the same problem always gives the same byte-exact command. The FIX step offers it to the LLM as the
template sweep-fix: the LLM decides whether it repairs the diagnosed fault (llm_fixer.py); without an
LLM it is used directly.

Only shapes M3 has a rule for are marked `checked` (M3 can check them, so they may run):
  - a Deployment scaled to 0: `kubectl scale deployment` back to the count it was last applied with,
    or to 1 when that isn't recorded (M3 checks scale);
  - a pod bound to a node that doesn't exist: `kubectl delete pod`, so its workload makes a new one
    (M3 checks delete pod). When the pod template itself names that node, deleting would bring the
    same pod back, so the template is patched instead;
  - pods no node takes because of a taint they don't tolerate: a patch of the pod template that adds a
    toleration for exactly that taint, keeping the template's own tolerations (a patch replaces the
    whole list);
  - pods no node takes because of a nodeSelector label no node has: a patch that drops those keys.
A pod-template patch is `kubectl patch deployment`, which M3 reads with its LLM formulation step and
checks like a rolling restart. M3 has no rule for anything else yet, so these go to a person instead
(`checked` False), with the exact command:
  - a network policy that cuts the app's pods off: `kubectl delete networkpolicy`;
  - pods no node takes because every node is cordoned: `kubectl uncordon`;
  - the same fixes on a StatefulSet (`kubectl scale statefulset`, `kubectl patch statefulset`).
No command is offered for a node that is not ready, a node affinity no node meets, pods too big for any
node, or storage: each needs a choice a person has to make.

A taint or label is added to a command only when it is made of the characters Kubernetes allows in one,
so a value can never break out of the command's quotes.
"""

import json
import re

from argus.diagnosis.core.models import Repair
from argus.diagnosis.loop.below import Node, _why_not, tolerates
from argus.diagnosis.loop.fixes import scale_command
from argus.diagnosis.loop.sweep import Finding, _by_owner, _Pod, _Workload

POLICY_SIGNALS = {
    "policy_denies_ingress",
    "policy_admits_nothing",
    "policy_wrong_port",
    "policy_denies_egress",
    "policy_blocks_dns",
}
PLACEMENT_SIGNALS = {
    "untolerated_taint",
    "node_selector_mismatch",
    "node_affinity_mismatch",
    "too_big_for_nodes",
    "nodes_cordoned",
    "nodes_not_ready",
}
SAFE = re.compile(r"[A-Za-z0-9._/-]{0,253}")  # what a taint's or label's key and value may hold


def repairs_for(
    found: list[Finding], pods: list[_Pod], nodes: list[Node], workloads: list[_Workload], namespace: str
) -> dict[str, Repair]:
    """component -> the write that undoes its worst problem now that has one."""
    by_name = {w.name: w for w in workloads}
    groups = _by_owner(pods)
    repairs: dict[str, Repair] = {}
    for f in sorted((f for f in found if f.now), key=lambda f: f.rank):
        if f.component in repairs:
            continue
        repair = _repair(f, by_name.get(f.component), groups.get(f.component, []), nodes, namespace)
        if repair is not None:
            repairs[f.component] = repair
    return repairs


def _repair(
    f: Finding, w: _Workload | None, group: list[_Pod], nodes: list[Node], namespace: str
) -> Repair | None:
    if f.signal in POLICY_SIGNALS and f.about:  # about: the policy's name
        return Repair(
            command=f"kubectl delete networkpolicy {f.about} -n {namespace}",
            checked=False,
            why=f"delete network policy {f.about}, which cuts {f.component} off",
        )
    if w is None or w.kind not in ("Deployment", "StatefulSet"):
        return None  # a DaemonSet or a bare pod: nothing here would bring its pods back the same way
    if f.signal == "scaled_to_zero":
        return _scale_back(w, namespace)
    if f.signal == "NodeNotFound":
        return _off_missing_node(w, group, namespace)
    if f.signal in PLACEMENT_SIGNALS:
        stuck = next((p for p in group if p.unscheduled), None)
        return _placed(w, stuck, nodes, namespace) if stuck is not None else None
    return None


def _scale_back(w: _Workload, namespace: str) -> Repair:
    replicas = w.applied_replicas or 1
    known = "as it was last applied" if w.applied_replicas else "its count before is not recorded"
    command = (
        scale_command(w.name, replicas, namespace)
        if w.kind == "Deployment"
        else f"kubectl scale statefulset {w.name} --replicas={replicas} -n {namespace}"
    )
    return Repair(
        command=command,
        checked=w.kind == "Deployment",
        why=f"scale {w.name} from 0 back to {replicas} replica{'s' if replicas != 1 else ''} ({known})",
    )


def _off_missing_node(w: _Workload, group: list[_Pod], namespace: str) -> Repair | None:
    bound = next((p for p in group if p.problem == "NodeNotFound"), None)
    if bound is None:
        return None
    gone = bound.node
    if w.template.get("nodeName"):  # the template binds every new pod to that node too
        return _patched(w, {"nodeName": None}, namespace, f"drop nodeName {gone} from {w.name}'s pods")
    return Repair(
        command=f"kubectl delete pod {bound.name} -n {namespace}",
        checked=True,
        why=f"delete pod {bound.name}, bound to node {gone} that does not exist; {w.name} makes a new one",
    )


def _placed(w: _Workload, stuck: _Pod, nodes: list[Node], namespace: str) -> Repair | None:
    """The smallest change that lets some node take the pods: tolerate one node's taints, drop the
    nodeSelector labels one node lacks, or (for a person) uncordon a node. Only for a node where that is
    the one thing in the way; the first such node by name."""
    reasons = {n.name: {kind for kind, _ in _why_not(stuck, n)} for n in sorted(nodes, key=lambda n: n.name)}
    by_name = {n.name: n for n in nodes}
    tainted = [name for name, kinds in reasons.items() if kinds == {"taint"}]
    if tainted:
        node = by_name[tainted[0]]
        new = [_toleration(t) for t in _blocking_taints(stuck, node)]
        if all(new):
            own = list(w.template.get("tolerations") or [])
            what = ", ".join(_taint_text(t) for t in new)
            return _patched(w, {"tolerations": own + new}, namespace, f"let {w.name}'s pods tolerate {what}")
    unlabelled = [name for name, kinds in reasons.items() if kinds == {"label"}]
    if unlabelled:
        labels = by_name[unlabelled[0]].labels
        missing = sorted(k for k, v in stuck.node_selector.items() if labels.get(k) != v)
        if missing and all(SAFE.fullmatch(k) for k in missing):
            what = ", ".join(f"{k}={stuck.node_selector[k]}" for k in missing)
            change = {"nodeSelector": {k: None for k in missing}}
            return _patched(
                w, change, namespace, f"drop nodeSelector {what}, which no node has, from {w.name}'s pods"
            )
    cordoned = [name for name, kinds in reasons.items() if kinds == {"cordoned"}]
    if cordoned:
        return Repair(
            command=f"kubectl uncordon {cordoned[0]}",
            checked=False,
            why=f"uncordon node {cordoned[0]} so it takes {w.name}'s pods again",
        )
    return None


def _blocking_taints(pod: _Pod, n: Node) -> list[dict]:
    """The taints on `n` that keep `pod` off it. Only asked of a node where every reason _why_not gives is
    "taint": a ready, uncordoned node, so none of these is Kubernetes' own state taint or control-plane's."""
    return [
        t
        for t in n.taints
        if t.get("effect") in ("NoSchedule", "NoExecute")
        and not any(tolerates(tol, t) for tol in pod.tolerations)
    ]


def _toleration(taint: dict) -> dict | None:
    """The toleration that matches exactly this taint; None when its key or value isn't plain."""
    key, value, effect = taint.get("key") or "", taint.get("value") or "", taint.get("effect") or ""
    if not key or not SAFE.fullmatch(key) or not SAFE.fullmatch(value) or not SAFE.fullmatch(effect):
        return None
    if value:
        return {"key": key, "operator": "Equal", "value": value, "effect": effect}
    return {"key": key, "operator": "Exists", "effect": effect}


def _taint_text(toleration: dict) -> str:
    value = f"={toleration['value']}" if toleration.get("value") else ""
    return f"{toleration['key']}{value}:{toleration['effect']}"


def _patched(w: _Workload, pod_spec: dict, namespace: str, why: str) -> Repair:
    """A patch of the pod template only (M3 checks a Deployment's like a rolling restart)."""
    body = json.dumps({"spec": {"template": {"spec": pod_spec}}}, separators=(",", ":"))
    return Repair(
        command=f"kubectl patch {w.kind.lower()} {w.name} -n {namespace} -p '{body}'",
        checked=w.kind == "Deployment",
        why=why,
    )
