"""SWEEP, below the app: nodes, where pods can go, network policies and storage (read-only, no LLM).

Part of M2's sweep (loop/sweep.py runs the reads and calls these). Each check turns what the reads show
into the sweep's lines, with the exact values a judge looks for: a taint and the pod's own tolerations,
a node label, a policy's name and ports, a claim's storage class.

A problem here is put on the workload it hurts: one whose pods no node can take, that a network policy
cuts off, or whose volume claim is stuck. Two are components of their own: a node that is not ready or
under pressure while it runs (or should run) the app's pods, and a network policy that cuts off the
whole namespace or more than a few workloads. Everything here is a state now, so it is a problem now.
"""

from dataclasses import dataclass
from datetime import datetime

from argus.diagnosis.loop.sweep import (
    Finding,
    _age,
    _ago,
    _by_owner,
    _closest_labels,
    _Pod,
    _quantity,
    _short,
    _some,
    _unique,
    _Workload,
)

PER_POLICY = 3  # a policy cutting off more workloads than this gets one line of its own, not one each

# A node condition that is True only when something is wrong -> the signal it gives.
NODE_TROUBLES = {
    "MemoryPressure": "node_memory_pressure",
    "DiskPressure": "node_disk_pressure",
    "PIDPressure": "node_pid_pressure",
    "NetworkUnavailable": "node_network_unavailable",
}
CONTROL_PLANE_TAINTS = {"node-role.kubernetes.io/control-plane", "node-role.kubernetes.io/master"}
# Taints Kubernetes puts on a cordoned or unready node itself: "cordoned" or "NotReady" says it plainer.
STATE_TAINTS = {
    "node.kubernetes.io/unschedulable",
    "node.kubernetes.io/not-ready",
    "node.kubernetes.io/unreachable",
}
# Tolerations Kubernetes adds to every pod (for 300 s): not the pod's own, so not listed as its own.
DEFAULT_TOLERATIONS = {"node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"}
# Why a node can't take a pod -> the signal, most telling first.
PLACEMENT_SIGNALS = {
    "taint": "untolerated_taint",
    "label": "node_selector_mismatch",
    "affinity": "node_affinity_mismatch",
    "size": "too_big_for_nodes",
    "cordoned": "nodes_cordoned",
    "not_ready": "nodes_not_ready",
    "control_plane": "untolerated_taint",
}
ONE_WRITER = {"ReadWriteOnce", "ReadWriteOncePod"}  # access modes for one node or one pod at a time
DEFAULT_CLASS = (
    "storageclass.kubernetes.io/is-default-class",
    "storageclass.beta.kubernetes.io/is-default-class",
)


# ---------- nodes ----------


@dataclass
class Node:
    name: str
    labels: dict[str, str]
    taints: list[dict]
    cordoned: bool
    ready: bool
    ready_text: str  # why it isn't ready, as its Ready condition says
    troubles: list[tuple[str, str]]  # (condition, its message) for pressure or network trouble now
    allocatable: dict[str, str]


def node(item: dict) -> Node:
    meta, spec, status = item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}
    conditions = {c.get("type"): c for c in status.get("conditions") or []}
    ready = conditions.get("Ready") or {"status": "True"}  # none listed: nothing says it isn't ready
    return Node(
        name=meta.get("name", ""),
        labels=meta.get("labels") or {},
        taints=spec.get("taints") or [],
        cordoned=bool(spec.get("unschedulable")),
        ready=ready.get("status") == "True",
        ready_text=_why(ready) if ready.get("status") != "True" else "",
        troubles=[
            (kind, _why(conditions[kind]))
            for kind in NODE_TROUBLES
            if (conditions.get(kind) or {}).get("status") == "True"
        ],
        allocatable=status.get("allocatable") or {},
    )


def _why(condition: dict) -> str:
    """ "Kubelet stopped posting node status (NodeStatusUnknown)": a condition's message, then its reason."""
    message = " ".join((condition.get("message") or "").split()).rstrip(".")
    reason = condition.get("reason") or ""
    return _short(f"{message} ({reason})" if message and reason else message or reason)


def mark_missing_nodes(pods: list[_Pod], nodes: list[Node]) -> None:
    """A pod bound to a node that doesn't exist can never run, whatever its last status says."""
    names = {n.name for n in nodes}
    for pod in pods:
        if names and pod.node and pod.node not in names:
            pod.problem, pod.detail = "NodeNotFound", f"bound to node {pod.node}, which does not exist"


def node_findings(nodes: list[Node], pods: list[_Pod]) -> list[Finding]:
    """A node not ready or under pressure now. A suspect while it runs the app's pods, or while it is not
    ready and the app's pods wait for a node; otherwise a line that blames nothing."""
    found: list[Finding] = []
    waiting = [p for p in pods if p.unscheduled]
    for n in nodes:
        trouble = [] if n.ready else [_state_now("NotReady", n.ready_text)]
        trouble += [_state_now(kind, why) for kind, why in n.troubles]
        if not trouble:
            continue
        signal = "node_not_ready" if not n.ready else NODE_TROUBLES[n.troubles[0][0]]
        text = f"node {'; '.join(trouble)}"
        here = [p for p in pods if p.node == n.name]
        if here:
            owners = _some(_unique(p.owner for p in here))
            found.append(
                Finding(
                    n.name,
                    signal,
                    f"{text}; it runs {len(here)} of this namespace's pods ({owners})",
                    True,
                    1,
                )
            )
        elif waiting and not n.ready:
            owners = _some(_unique(p.owner for p in waiting))
            text += f"; {len(waiting)} of this namespace's pods wait for a node ({owners})"
            found.append(Finding(n.name, signal, text, True, 1))
        else:
            found.append(
                Finding(n.name, signal, f"{text}, but it runs none of this namespace's pods", False, 22)
            )
    return found


def _state_now(state: str, why: str) -> str:
    return f"{state} now: {why}" if why else f"{state} now"


# ---------- placement: why no node takes a pod ----------


def placement_findings(pods: list[_Pod], nodes: list[Node]) -> list[Finding]:
    """For a workload whose pods the scheduler can't place: what keeps each node from taking them, with
    the exact taints, labels and sizes. Nothing when some node passes every check here: then the reason
    is one this can't see (room taken by other pods, a volume), and the scheduler's message says it."""
    found: list[Finding] = []
    if not nodes:
        return found
    for owner, group in _by_owner(pods).items():
        stuck = next((p for p in group if p.unscheduled), None)
        if stuck is None:
            continue
        why = {n.name: _why_not(stuck, n) for n in nodes}
        if not all(why.values()):
            continue
        # A control-plane node the pods don't tolerate is kept for the cluster's own pods: it refuses the
        # app's by design, so it is named only when there is no other node.
        shown = {name: r for name, r in why.items() if all(k != "control_plane" for k, _ in r)} or why
        nodes_by_reason: dict[str, list[str]] = {}
        for name, reasons in shown.items():
            nodes_by_reason.setdefault(", ".join(text for _, text in reasons), []).append(name)
        text = "no node can take its pods now: " + "; ".join(
            f"node{'s' if len(names) > 1 else ''} {_some(names)}: {reason}"
            for reason, names in nodes_by_reason.items()
        )
        kinds = {k for reasons in shown.values() for k, _ in reasons}
        if kinds & {"taint", "control_plane"}:
            text += f"; its pods tolerate {_tolerations(stuck.tolerations)}"
        signal = next(PLACEMENT_SIGNALS[k] for k in PLACEMENT_SIGNALS if k in kinds)
        found.append(Finding(owner, signal, text, True, 4))
    return found


def _why_not(pod: _Pod, n: Node) -> list[tuple[str, str]]:
    """What keeps node `n` from taking `pod`, as (kind, text); [] when nothing checked here does."""
    reasons: list[tuple[str, str]] = []
    if n.cordoned:
        reasons.append(("cordoned", "cordoned"))
    if not n.ready:
        reasons.append(("not_ready", "NotReady"))
    for taint in n.taints:
        if taint.get("effect") not in ("NoSchedule", "NoExecute"):
            continue  # PreferNoSchedule only steers the scheduler away
        if any(tolerates(t, taint) for t in pod.tolerations):
            continue
        key = taint.get("key", "")
        if key in STATE_TAINTS and (n.cordoned or not n.ready):
            continue  # Kubernetes' own mark for the state already named
        kind = "control_plane" if key in CONTROL_PLANE_TAINTS else "taint"
        reasons.append((kind, f"taint {_taint(taint)} not tolerated"))
    missing = [f"{k}={v}" for k, v in sorted(pod.node_selector.items()) if n.labels.get(k) != v]
    if missing:
        reasons.append(("label", f"no label {', '.join(missing)}"))
    if pod.affinity and not any(_term_matches(term, n) for term in pod.affinity):
        reasons.append(("affinity", f"node affinity {_terms(pod.affinity)} not met"))
    for resource in ("cpu", "memory"):
        asked, has = pod.requests.get(resource), n.allocatable.get(resource)
        size = _quantity(has) if has else None
        if asked and size is not None and asked[0] > size:
            reasons.append(("size", f"{resource} {has} allocatable, its pods request {asked[1]}"))
    return reasons


def tolerates(toleration: dict, taint: dict) -> bool:
    """Kubernetes' rule: the same effect (or none given), and the same key and value, or the key alone
    with Exists; Exists with no key tolerates every taint."""
    if toleration.get("effect") and toleration["effect"] != taint.get("effect"):
        return False
    if toleration.get("operator") == "Exists":
        return not toleration.get("key") or toleration["key"] == taint.get("key")
    same_value = (toleration.get("value") or "") == (taint.get("value") or "")
    return toleration.get("key") == taint.get("key") and same_value


def _taint(taint: dict) -> str:
    """ "sre-fault=blocked:NoSchedule", as kubectl writes a taint."""
    value = f"={taint['value']}" if taint.get("value") else ""
    return f"{taint.get('key', '')}{value}:{taint.get('effect', '')}"


def _tolerations(tolerations: list[dict]) -> str:
    """ "only dummy-key:NoSchedule", or "no taints": the pod's own tolerations, as written."""
    own = [t for t in tolerations if t.get("key") not in DEFAULT_TOLERATIONS]
    if not own:
        return "no taints"
    texts = []
    for t in own:
        text = (
            (t.get("key") or "every taint")
            if t.get("operator") == "Exists"
            else f"{t.get('key', '')}={t.get('value') or ''}"
        )
        texts.append(f"{text}:{t['effect']}" if t.get("effect") else text)
    return "only " + ", ".join(texts)


def _term_matches(term: dict, n: Node) -> bool:
    """One required node-affinity term: every expression holds for the node's labels (matchFields: its
    name). An empty term matches no node, as in Kubernetes."""
    on_labels, on_fields = term.get("matchExpressions") or [], term.get("matchFields") or []
    if not on_labels and not on_fields:
        return False
    fields = {"metadata.name": n.name}
    return all(_holds(e, n.labels) for e in on_labels) and all(_holds(e, fields) for e in on_fields)


def _holds(expression: dict, labels: dict[str, str]) -> bool:
    key, operator = expression.get("key", ""), expression.get("operator", "")
    values = expression.get("values") or []
    if operator == "In":
        return key in labels and labels[key] in values
    if operator == "NotIn":
        return key not in labels or labels[key] not in values
    if operator == "Exists":
        return key in labels
    if operator == "DoesNotExist":
        return key not in labels
    if operator in ("Gt", "Lt") and key in labels and values:
        try:
            has, bound = int(labels[key]), int(values[0])
        except ValueError:
            return False
        return has > bound if operator == "Gt" else has < bound
    return False


def _terms(terms: list[dict]) -> str:
    """ "kubernetes.io/hostname In [kind-worker3]": the terms as written, "or" between terms."""
    return " or ".join(
        " and ".join(
            _expression(e) for e in [*(t.get("matchExpressions") or []), *(t.get("matchFields") or [])]
        )
        or "(empty)"
        for t in terms
    )


def _expression(e: dict) -> str:
    values = f" [{', '.join(e['values'])}]" if e.get("values") else ""
    return f"{e.get('key', '')} {e.get('operator', '')}{values}"


# ---------- network policies ----------


@dataclass
class Policy:
    name: str
    selector: dict  # its podSelector: the pods it applies to; {} is every pod in the namespace
    types: list[str]  # Ingress, Egress
    ingress: list[dict]
    egress: list[dict]
    age_s: float | None


def policy(item: dict, now: datetime) -> Policy:
    meta, spec = item.get("metadata") or {}, item.get("spec") or {}
    # Without policyTypes, Kubernetes takes Ingress, and Egress too when there are egress rules.
    types = spec.get("policyTypes") or ["Ingress", *(["Egress"] if spec.get("egress") else [])]
    return Policy(
        name=meta.get("name", ""),
        selector=spec.get("podSelector") or {},
        types=list(types),
        ingress=spec.get("ingress") or [],
        egress=spec.get("egress") or [],
        age_s=_age(meta.get("creationTimestamp"), now),
    )


def policy_findings(
    policies: list[Policy], pods: list[_Pod], workloads: list[_Workload], kinds: dict[str, str]
) -> list[Finding]:
    """A network policy that shuts the app's pods off: from all incoming or all outgoing traffic, from
    every caller (it lets in only pods that don't exist), from the port they serve on, or from DNS.
    A policy that lets some callers in is not judged: a needed caller can't be told from one kept out
    on purpose. A policy with a line of its own goes into `kinds` as a NetworkPolicy."""
    found: list[Finding] = []
    label_sets: dict[str, list[dict[str, str]]] = {}
    for pod in pods:
        label_sets.setdefault(pod.owner, []).append(pod.labels)
    for w in workloads:
        label_sets.setdefault(w.name, []).append(w.template_labels)
    for pol in policies:
        selected = [w for w, sets in label_sets.items() if any(selects(pol.selector, s) for s in sets)]
        if not selected:
            continue  # it applies to none of the app's pods
        everyone = not (pol.selector.get("matchLabels") or pol.selector.get("matchExpressions"))
        whole = everyone or len(selected) > PER_POLICY
        chosen = [p for p in pods if selects(pol.selector, p.labels)]
        problems = _policy_problems(pol, chosen, pods, "the pods it selects" if whole else "its pods")
        created = f" (created {_ago(pol.age_s)} ago)" if pol.age_s is not None else ""
        if whole and problems:
            kinds[pol.name] = "NetworkPolicy"
            scope = "every pod in the namespace" if everyone else f"the pods of {len(selected)} workloads"
            scope += "" if everyone else f" ({_some(selected)})"
            for signal, text in problems:
                text = f"network policy that {text}; it selects {scope}{created}"
                found.append(Finding(pol.name, signal, text, True, 4, about=pol.name))
            continue
        for workload in selected:
            for signal, text in problems:
                text_ = f"network policy {pol.name} {text}{created}"
                found.append(Finding(workload, signal, text_, True, 4, about=pol.name))
    return found


def _policy_problems(pol: Policy, chosen: list[_Pod], pods: list[_Pod], whose: str) -> list[tuple[str, str]]:
    """(signal, text) for each way the policy shuts `chosen` (the pods it selects) off."""
    problems: list[tuple[str, str]] = []
    if "Ingress" in pol.types:
        open_rules = [rule for rule in pol.ingress if _admits_someone(rule, pods)]
        served: set = set().union(*(p.ports for p in chosen)) if chosen else set()
        numbers = sorted(v for v in served if isinstance(v, int))
        if not pol.ingress:
            problems.append(("policy_denies_ingress", f"blocks all incoming traffic to {whose} now"))
        elif not open_rules:
            sources = [
                peer.get("podSelector") or {} for rule in pol.ingress for peer in rule.get("from") or []
            ]
            text = f"lets in only traffic from pods with {' or '.join(map(_selector_text, sources))}"
            text += ", which no pod has now"
            closest = next(
                (c for s in sources if (c := _closest_labels(s.get("matchLabels") or {}, pods))), ""
            )
            problems.append(("policy_admits_nothing", text + (f" (closest: {closest})" if closest else "")))
        elif (
            numbers
            and all(r.get("ports") for r in open_rules)
            and not any(_port_open(port, served) for r in open_rules for port in r["ports"])
        ):
            allowed = ", ".join(_port_text(port) for r in open_rules for port in r["ports"])
            serve = ", ".join(map(str, numbers))
            problems.append(
                ("policy_wrong_port", f"lets in only port {allowed}, but {whose} serve on port {serve} now")
            )
    if "Egress" in pol.types:
        if not pol.egress:
            problems.append(
                ("policy_denies_egress", f"blocks all outgoing traffic from {whose} now, DNS included")
            )
        elif all(r.get("ports") for r in pol.egress) and not any(
            _port_open(port, {53}) for r in pol.egress for port in r["ports"]
        ):
            allowed = ", ".join(_port_text(port) for r in pol.egress for port in r["ports"])
            text = f"lets {whose} send traffic only to port {allowed} now, so DNS (port 53) is blocked"
            problems.append(("policy_blocks_dns", text))
    return problems


def _admits_someone(rule: dict, pods: list[_Pod]) -> bool:
    """An ingress rule lets someone in: it names no sources, or a source this can't judge (another
    namespace, an address block), or pods that exist here."""
    peers = rule.get("from") or []
    if not peers:
        return True
    for peer in peers:
        if "namespaceSelector" in peer or "ipBlock" in peer:
            return True
        if any(selects(peer.get("podSelector") or {}, p.labels) for p in pods):
            return True
    return False


def selects(selector: dict, labels: dict[str, str]) -> bool:
    """A label selector (matchLabels and matchExpressions) holds; an empty one selects every pod."""
    return all(labels.get(k) == v for k, v in (selector.get("matchLabels") or {}).items()) and all(
        _holds(e, labels) for e in selector.get("matchExpressions") or []
    )


def _selector_text(selector: dict) -> str:
    parts = [f"{k}={v}" for k, v in sorted((selector.get("matchLabels") or {}).items())]
    parts += [_expression(e) for e in selector.get("matchExpressions") or []]
    return ",".join(parts) or "any labels"


def _port_open(rule_port: dict, served: set) -> bool:
    """A rule's port lets in one of `served` (numbers, or the pods' port names)."""
    port = rule_port.get("port")
    if port is None:
        return True  # every port of its protocol
    if isinstance(port, str) and not port.isdigit():
        return port in served
    first = int(port)
    last = int(rule_port.get("endPort") or first)
    return any(isinstance(s, int) and first <= s <= last for s in served)


def _port_text(rule_port: dict) -> str:
    port, end = rule_port.get("port"), rule_port.get("endPort")
    return "any" if port is None else f"{port}-{end}" if end else str(port)


# ---------- storage ----------


@dataclass
class Claim:
    name: str
    phase: str  # Pending, Bound or Lost
    storage_class: str | None  # None: it names none, so the default class applies; "": none at all
    size: str
    modes: list[str]
    volume: str


@dataclass
class Volume:
    name: str
    phase: str
    storage_class: str
    size: str
    modes: list[str]
    affinity: list[dict]  # the nodes it can be used on: required node-affinity terms


@dataclass
class StorageClass:
    name: str
    default: bool
    waits_for_pod: bool  # volumeBindingMode WaitForFirstConsumer: claims stay Pending until a pod is placed


def claim(item: dict) -> Claim:
    meta, spec, status = item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}
    return Claim(
        name=meta.get("name", ""),
        phase=status.get("phase") or "",
        storage_class=spec.get("storageClassName"),
        size=str(((spec.get("resources") or {}).get("requests") or {}).get("storage") or ""),
        modes=spec.get("accessModes") or [],
        volume=spec.get("volumeName") or "",
    )


def volume(item: dict) -> Volume:
    meta, spec, status = item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}
    required = (spec.get("nodeAffinity") or {}).get("required") or {}
    return Volume(
        name=meta.get("name", ""),
        phase=status.get("phase") or "",
        storage_class=spec.get("storageClassName") or "",
        size=str((spec.get("capacity") or {}).get("storage") or ""),
        modes=spec.get("accessModes") or [],
        affinity=required.get("nodeSelectorTerms") or [],
    )


def storage_class(item: dict) -> StorageClass:
    meta = item.get("metadata") or {}
    annotations = meta.get("annotations") or {}
    return StorageClass(
        name=meta.get("name", ""),
        default=any(annotations.get(a) == "true" for a in DEFAULT_CLASS),
        waits_for_pod=item.get("volumeBindingMode") == "WaitForFirstConsumer",
    )


def storage_findings(
    pods: list[_Pod],
    claims: dict[str, Claim],
    volumes: list[Volume],
    classes: dict[str, StorageClass],
    nodes: list[Node],
    claims_ok: bool,
    volumes_ok: bool,
) -> list[Finding]:
    """A volume claim the app's pods mount that is missing, Pending (with why, when the reads show it),
    Lost, tied to a volume no node can use, or shared by two workloads though only one may write.
    `claims_ok`, `volumes_ok`: whether those reads worked; a read that failed proves nothing missing."""
    found: list[Finding] = []
    users: dict[str, list[_Pod]] = {}
    for pod in pods:
        for name in pod.claims:
            users.setdefault(name, []).append(pod)
    by_name = {v.name: v for v in volumes}
    for name, group in users.items():
        owners = _unique(p.owner for p in group)
        found_claim = claims.get(name)
        problem: tuple[str, str] | None = None
        if found_claim is None:
            if claims_ok and any(p.problem for p in group):
                problem = ("claim_missing", f"its pods mount volume claim {name}, which does not exist")
        elif found_claim.phase == "Pending":
            text = _pending(found_claim, classes, volumes, volumes_ok, group)
            problem = ("claim_pending", text) if text else None
        elif found_claim.phase == "Lost":
            gone = found_claim.volume or "?"
            problem = ("claim_lost", f"volume claim {name} is Lost now: its volume {gone} is gone")
        elif found_claim.volume in by_name and any(p.unscheduled for p in group):
            problem = _volume_on_no_node(found_claim, by_name[found_claim.volume], nodes)
        if problem is not None:
            found += [Finding(owner, problem[0], problem[1], True, 3) for owner in owners]
        elif found_claim is not None and len(owners) > 1 and set(found_claim.modes) & ONE_WRITER:
            modes = ", ".join(found_claim.modes)
            for owner in owners:
                if any(p.problem or p.restarts for p in group if p.owner == owner):
                    others = _some([o for o in owners if o != owner])
                    text = f"volume claim {name} ({modes}) is also mounted by the pods of {others}"
                    found.append(Finding(owner, "claim_shared", text, True, 5))
    return found


def _pending(
    c: Claim, classes: dict[str, StorageClass], volumes: list[Volume], volumes_ok: bool, group: list[_Pod]
) -> str | None:
    """Why a claim is Pending, as far as the reads show; None when it only waits for its pod to be placed."""
    named = c.storage_class
    if named:
        kind = f"storage class {named}"
    else:
        kind = "no storage class" if named == "" else "the default storage class"
    details = ", ".join(t for t in (kind, c.size, *c.modes) if t)
    base = f"volume claim {c.name} is Pending now ({details})"
    if not volumes_ok:
        return base  # the storage classes weren't read, so nothing more can be said
    if named == "":  # no class: it needs a free volume made by hand
        free = [
            v
            for v in volumes
            if v.phase == "Available"
            and not v.storage_class
            and set(c.modes) <= set(v.modes)
            and _at_least(v.size, c.size)
        ]
        return base if free else f"{base}: it needs a free volume made by hand, and none fits"
    cls = classes.get(named) if named else next((s for s in classes.values() if s.default), None)
    if cls is None:
        missing = (
            f"storage class {named} does not exist" if named else "the cluster has no default storage class"
        )
        return f"{base}: {missing}"
    if cls.waits_for_pod and any(p.unscheduled for p in group):
        return None  # it is waiting for its pod, and the pod's own lines say why that can't be placed
    return base


def _volume_on_no_node(c: Claim, v: Volume, nodes: list[Node]) -> tuple[str, str] | None:
    """A bound volume that can be used only on nodes that don't exist, or that aren't ready."""
    if not v.affinity or not nodes:
        return None
    fits = [n for n in nodes if any(_term_matches(t, n) for t in v.affinity)]
    where = f"volume claim {c.name} is bound to volume {v.name}, which can be used only on"
    if not fits:
        return "volume_node_conflict", f"{where} nodes with {_terms(v.affinity)}, and no node has that now"
    if all(n.cordoned or not n.ready for n in fits):
        states = ", ".join(f"{n.name} ({'NotReady' if not n.ready else 'cordoned'})" for n in fits)
        return "volume_node_conflict", f"{where} node {states} now"
    return None


def _at_least(has: str, wanted: str) -> bool:
    have, want = _quantity(has), _quantity(wanted)
    return have is None or want is None or have >= want
