"""SWEEP step: M2's own first look at the cluster, before any guess (read-only, no LLM).

Eight fixed reads. In the app's namespace: pods; deployments, statefulsets and daemonsets; services and
endpoints; events; network policies; volume claims. Below it: nodes; volumes and storage classes.
Plain Python turns them into one short line per problem: the component, what is wrong, the exact values
the reads show (memory limit, image, port, selector, taint, storage class), and whether it is wrong now
or was wrong only in the past. SREGym's noise (a pod killed, a delay, a burst of load) passes within
minutes, so only what is wrong now makes a component a suspect; past trouble is reported as past.
The checks on the app's own objects are here; those below it (nodes, where pods can go, network
policies, storage) are in loop/below.py. With `logs` (ARGUS_M2_SWEEP_LOGS), one more read per workload
gives the errors in its own logs, cleaned of secrets and IPs (loop/logs.py).

merge() adds the lines to M1's context, so the adapter turns them into candidates like any other
evidence: a component with a problem now counts as failing, and each such problem is one signal.
Not read yet: Calico's own policies (crd.projectcalico.org).
"""

import difflib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from argus.contracts import AnomalySignal, SemanticContext, ServiceNode
from argus.diagnosis.core.models import Repair
from argus.diagnosis.loop.context_adapter import signal_lines
from argus.diagnosis.ports.base import ReadExecutor, guarded_run

READS = {
    "pods": "kubectl get pods -n {ns} -o json",
    "workloads": "kubectl get deployments,statefulsets,daemonsets -n {ns} -o json",
    "services": "kubectl get services,endpoints -n {ns} -o json",
    "events": "kubectl get events -n {ns} -o json",
    "policies": "kubectl get networkpolicies.networking.k8s.io -n {ns} -o json",
    "claims": "kubectl get persistentvolumeclaims -n {ns} -o json",
    # Below the namespace: the cluster-wide objects its pods run on and store in.
    "nodes": "kubectl get nodes -o json",
    "volumes": "kubectl get persistentvolumes,storageclasses -o json",
}
RECENT_S = 180  # a warning seen this recently, on a component that is unhealthy now, is still happening
YOUNG_S = 120  # a pod this young that is only starting was probably just replaced (noise kills pods)
CRASH_RESTARTS, CRASH_WINDOW_S = 3, 300  # this many restarts, the last this recently: still crashing
MAX_LINES = 12  # the sweep's lines in the context, problems now first
PER_COMPONENT = 3  # so one noisy component can't push the others out
NAMES_SHOWN = 4  # workloads or nodes named in one line; the rest are counted
MESSAGE_CHARS = 160

# How bad a pod state is: the worst one names a workload's problem. Unknown reasons rank 5.
POD_RANK = {
    "CrashLoopBackOff": 0,
    "OOMKilled": 1,
    "ImagePullBackOff": 2,
    "ErrImagePull": 2,
    "InvalidImageName": 2,
    "CreateContainerConfigError": 3,
    "CreateContainerError": 3,
    "RunContainerError": 3,
    "Unschedulable": 4,
    "NodeNotFound": 4,
    "Error": 4,
    "Evicted": 6,
    "ContainerCreating": 7,
    "NotReady": 8,
}
STARTING = {"ContainerCreating", "PodInitializing", "NotReady"}  # how a freshly replaced pod looks
IMAGE_REASONS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}

QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)([a-zA-Z]{0,2})")  # 500m, 2, 1.5Gi, 64Mi
UNITS = {
    "": 1.0,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "Ki": 2.0**10,
    "Mi": 2.0**20,
    "Gi": 2.0**30,
    "Ti": 2.0**40,
}


@dataclass
class Finding:
    """One problem the sweep saw: `text` is the line without its "component: " prefix."""

    component: str
    signal: str  # a short name, e.g. CrashLoopBackOff, no_endpoints, untolerated_taint, claim_pending
    text: str
    now: bool  # wrong now; False: only in the past (healthy now, or a warning seen long ago), or harmless
    rank: int = 5  # lower is worse; orders the lines
    about: str = ""  # the object it is about when that isn't the component, e.g. a network policy's name
    # For the second look (loop/second_look.py): how long ago the problem began and its evidence was last
    # seen, when the reads say; and whether it is a problem now only while another one on its component is
    # (a warning event).
    started_s: float | None = None
    last_s: float | None = None
    tied: bool = False

    def line(self) -> str:
        return f"{self.component}: {self.text}"


@dataclass
class SweepReport:
    """What the sweep read and found; merge() hands it to the adapter, summary() to the trajectory."""

    namespace: str
    at: datetime
    reads: list[dict] = field(default_factory=list)  # {"what", "command", "ok", "note"}
    findings: list[Finding] = field(default_factory=list)  # worst first, already capped
    uncapped: list[Finding] = field(default_factory=list)  # every finding, before the cap
    logs_read: set[str] = field(default_factory=set)  # workloads whose logs were read
    second_look: dict | None = None  # what the second look checked and what passed (loop/second_look.py)
    statuses: dict[str, str] = field(default_factory=dict)  # workload -> its worst pod state, or Running
    replicas: dict[str, int] = field(default_factory=dict)  # workload -> desired replicas
    names: list[str] = field(default_factory=list)  # every workload and service in the namespace
    changes: list[dict] = field(default_factory=list)  # workloads changed since they were created
    # component -> Deployment, StatefulSet or DaemonSet, or Node or NetworkPolicy for one with its own line
    kinds: dict[str, str] = field(default_factory=dict)
    # component -> the write that undoes its worst problem now, when one is known (loop/repairs.py)
    repairs: dict[str, Repair] = field(default_factory=dict)

    def now(self) -> list[Finding]:
        return [f for f in self.findings if f.now]

    def note(self) -> str:
        ok = sum(1 for r in self.reads if r["ok"])
        now = len(self.now())
        return (
            f"M2's sweep of {self.namespace}: {ok}/{len(self.reads)} reads ok, "
            f"{now} problem(s) now, {len(self.findings) - now} in the past only"
        )

    def merge(self, context: SemanticContext) -> SemanticContext:
        """M1's context plus what the sweep saw. The sweep's lines come first, then M1's own lines.

        Each problem now is one k8s signal and makes its component failing; past problems are only
        lines. Pod states join M1's nodes, replacing M1's (older) state for the same name.
        """
        now = self.now()
        signals = [
            AnomalySignal(
                service=f.component,
                source="log" if f.signal.startswith("log_") else "k8s",  # log_error, log_fatal: loop/logs.py
                name=f.signal,
                timestamp=self.at,
                evidence=f.text,
            )
            for f in now
        ]
        nodes = {n.name: n for n in context.nodes}
        for name, status in self.statuses.items():
            nodes[name] = ServiceNode(name=name, k8s_status=status, replicas=self.replicas.get(name))
        # M1's own lines, exactly as the adapter would show them, so adding anomalies hides nothing of M1's.
        m1_lines = context.anomalies or signal_lines(context)
        return context.model_copy(
            update={
                "anomalies": _unique([*(f.line() for f in self.findings), *m1_lines]),
                "services": _unique([*context.services, *self.names]),
                "kept_signals": [*context.kept_signals, *signals],
                "nodes": list(nodes.values()),
                "failing_services": _unique([*context.failing_services, *(f.component for f in now)]),
                "notes": "; ".join(n for n in (context.notes, self.note()) if n),
            }
        )

    def summary(self) -> dict:
        """For the trajectory: what was read, what was found, and what changed since creation."""
        return {
            "namespace": self.namespace,
            "reads": [{"command": r["command"], "ok": r["ok"], "note": r["note"]} for r in self.reads],
            "now": [f.line() for f in self.findings if f.now],
            "past": [f.line() for f in self.findings if not f.now],
            "changes": self.changes,
            "repairs": {c: r.model_dump() for c, r in self.repairs.items()},
            **({"second_look": self.second_look} if self.second_look is not None else {}),
        }


def now_utc() -> datetime:
    """The sweep's clock: ages are measured from it. Tests replace it to fix the time."""
    return datetime.now(UTC)


def run_sweep(
    reads: ReadExecutor, namespace: str, now: datetime | None = None, logs: bool = False
) -> SweepReport:
    """Run the eight reads and turn them into findings; with `logs`, also read each workload's logs.
    A failed or unreadable read is noted and skipped."""
    # Here, not at the top: below.py and logs.py build on this module.
    from argus.diagnosis.loop import below
    from argus.diagnosis.loop.logs import log_findings
    from argus.diagnosis.loop.repairs import repairs_for

    report = SweepReport(namespace=namespace, at=now or now_utc())
    items = {
        what: _read(reads, what, command.format(ns=namespace), report) for what, command in READS.items()
    }
    nodes = [below.node(item) for item in items["nodes"]]
    pods = [p for p in (_pod(item, report.at) for item in items["pods"]) if p is not None]
    below.mark_missing_nodes(pods, nodes)
    workloads = [
        _workload(item, report.at) for item in items["workloads"] if item.get("kind") in WORKLOAD_KINDS
    ]
    services = [i for i in items["services"] if i.get("kind") == "Service"]
    policies = [below.policy(item, report.at) for item in items["policies"]]
    claims = {c.name: c for c in (below.claim(item) for item in items["claims"])}
    volumes = [below.volume(i) for i in items["volumes"] if i.get("kind") == "PersistentVolume"]
    classes = {
        c.name: c
        for c in (below.storage_class(i) for i in items["volumes"] if i.get("kind") == "StorageClass")
    }
    known = sorted({w.name for w in workloads} | {p.owner for p in pods}, key=len, reverse=True)

    found = _pod_findings(pods, {w.name for w in workloads if w.revision > 1}, report)
    found += _workload_findings(workloads, pods, report)
    found += _service_findings(services, pods, workloads)
    found += below.node_findings(nodes, pods)
    found += below.placement_findings(pods, nodes)
    found += below.policy_findings(policies, pods, workloads, report.kinds)
    found += below.storage_findings(
        pods, claims, volumes, classes, nodes, _read_ok(report, "claims"), _read_ok(report, "volumes")
    )
    claim_owner = {name: p.owner for p in pods for name in p.claims}
    unhealthy = {f.component for f in found if f.now}
    found += _event_findings(items["events"], pods, known, unhealthy, report.at, claim_owner)
    if logs:  # ARGUS_M2_SWEEP_LOGS: the errors in each workload's own logs
        found += log_findings(reads, namespace, pods, found, report, _ip_names(services, pods))
    report.repairs = repairs_for(found, pods, nodes, workloads, namespace)
    report.uncapped = list(found)
    report.findings = _capped(found)
    report.names = _unique([*(w.name for w in workloads), *(p.owner for p in pods), *_names(services)])
    node_names = {n.name for n in nodes}
    report.kinds.update({f.component: "Node" for f in found if f.component in node_names})
    report.kinds.update({w.name: w.kind for w in workloads})
    report.changes = [
        {"workload": w.name, "revision": w.revision, "rolled_out": _ago(w.rolled_out_s)}
        for w in workloads
        if w.revision > 1
    ]
    return report


# ---------- reading ----------


def _read(reads: ReadExecutor, what: str, command: str, report: SweepReport) -> list[dict]:
    """The items of one list read; [] when it failed or isn't a JSON list."""
    result = guarded_run(reads, command)
    note = ""
    items: list[dict] = []
    if not result.ok:
        note = result.output.strip().splitlines()[0][:MESSAGE_CHARS] if result.output.strip() else "failed"
    else:
        try:
            items = [i for i in json.loads(result.output).get("items", []) if isinstance(i, dict)]
        except (ValueError, AttributeError):
            note = "unreadable output (not a JSON list)"
    report.reads.append({"what": what, "command": command, "ok": result.ok and not note, "note": note})
    return items


def _read_ok(report: SweepReport, what: str) -> bool:
    """Whether a read worked: an empty list from a read that failed proves nothing is missing."""
    return any(r["what"] == what and r["ok"] for r in report.reads)


# ---------- pods ----------


@dataclass
class _Pod:
    name: str
    owner: str  # the workload that runs it: deployment, statefulset, daemonset or job; else the pod
    labels: dict[str, str]
    age_s: float | None
    problem: str | None  # its worst state now; None when it is up and ready
    detail: str  # what Kubernetes says about that state
    restarts: int
    last_exit: str  # e.g. "OOMKilled (exit 137)"
    last_restart_s: float | None
    ports: set[int | str]  # declared container ports, by number and by name
    limits: list[str]  # memory limits of its containers
    images: list[str]
    node: str = ""  # the node it is bound to; "" while it waits for one
    unscheduled: bool = False  # the scheduler found no node for it
    tolerations: list[dict] = field(default_factory=list)
    node_selector: dict[str, str] = field(default_factory=dict)
    affinity: list[dict] = field(default_factory=list)  # required node-affinity terms (any one will do)
    requests: dict[str, tuple[float, str]] = field(default_factory=dict)  # cpu/memory -> (amount, as written)
    claims: list[str] = field(default_factory=list)  # the volume claims it mounts
    containers: list[str] = field(default_factory=list)  # its containers' names, in the spec's order
    restarted: str = ""  # the container whose previous run ended last; "" when none has restarted
    ran: bool = False  # a container is running or has run, so there are logs to read
    ip: str = ""  # its pod IP: an error naming this address is about this pod's workload
    unready_s: float | None = None  # how long ago its Ready condition turned False, when it is not ready


def _pod(item: dict, now: datetime) -> _Pod | None:
    meta, spec, status = item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}
    if status.get("phase") == "Succeeded" or meta.get("deletionTimestamp"):
        return None  # a finished job's pod, or one on its way out (noise kills pods): nothing to judge
    containers = spec.get("containers") or []
    states = status.get("containerStatuses") or []
    ended = sorted(  # (container, how its previous run ended), the latest last
        (
            (s.get("name", ""), s["lastState"]["terminated"])
            for s in states
            if (s.get("lastState") or {}).get("terminated")
        ),
        key=lambda pair: pair[1].get("finishedAt") or "",
    )
    last = [terminated for _, terminated in ended]
    problem, detail = _pod_problem(status, states)
    scheduled = next((c for c in status.get("conditions") or [] if c.get("type") == "PodScheduled"), {})
    ready = next((c for c in status.get("conditions") or [] if c.get("type") == "Ready"), {})
    node_affinity = (spec.get("affinity") or {}).get("nodeAffinity") or {}
    required = node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    return _Pod(
        name=meta.get("name", ""),
        owner=_owner(meta),
        labels=meta.get("labels") or {},
        age_s=_age(meta.get("creationTimestamp"), now),
        problem=problem,
        detail=detail,
        restarts=sum(int(s.get("restartCount") or 0) for s in states),
        last_exit=f"{last[-1].get('reason') or 'exit'} (exit {last[-1].get('exitCode')})" if last else "",
        last_restart_s=_age(last[-1].get("finishedAt"), now) if last else None,
        ports={
            value
            for c in containers
            for p in c.get("ports") or []
            for value in (p.get("containerPort"), p.get("name"))
            if value is not None
        },
        limits=[
            c["resources"]["limits"]["memory"]
            for c in containers
            if ((c.get("resources") or {}).get("limits") or {}).get("memory")
        ],
        images=[c.get("image", "") for c in containers],
        node=spec.get("nodeName") or "",
        unscheduled=scheduled.get("status") == "False",
        tolerations=spec.get("tolerations") or [],
        node_selector=spec.get("nodeSelector") or {},
        affinity=required.get("nodeSelectorTerms") or [],
        requests=_requests(containers),
        claims=[
            v["persistentVolumeClaim"]["claimName"]
            for v in spec.get("volumes") or []
            if (v.get("persistentVolumeClaim") or {}).get("claimName")
        ],
        containers=[c["name"] for c in containers if c.get("name")],
        restarted=ended[-1][0] if ended else "",
        ran=bool(ended) or any({"running", "terminated"} & set(s.get("state") or {}) for s in states),
        ip=status.get("podIP") or "",
        unready_s=_age(ready.get("lastTransitionTime"), now) if ready.get("status") == "False" else None,
    )


def _pod_problem(status: dict, states: list[dict]) -> tuple[str | None, str]:
    """The pod's worst state now and what Kubernetes says about it; (None, "") when it is ready."""
    if status.get("phase") == "Failed":
        return status.get("reason") or "Failed", status.get("message") or ""
    for prefix, group in (("Init:", status.get("initContainerStatuses") or []), ("", states)):
        for s in group:
            waiting = (s.get("state") or {}).get("waiting") or {}
            if waiting.get("reason") and waiting["reason"] not in ("ContainerCreating", "PodInitializing"):
                return prefix + waiting["reason"], waiting.get("message") or ""
            terminated = (s.get("state") or {}).get("terminated") or {}
            if prefix == "" and terminated.get("reason") and terminated["reason"] != "Completed":
                return terminated["reason"], terminated.get("message") or ""
    conditions = {c.get("type"): c for c in status.get("conditions") or []}
    scheduled = conditions.get("PodScheduled") or {}
    if scheduled.get("status") == "False":
        return scheduled.get("reason") or "Unschedulable", scheduled.get("message") or ""
    if status.get("phase") == "Pending":
        return "ContainerCreating", ""
    if (conditions.get("Ready") or {}).get("status") != "True":
        return "NotReady", ""
    return None, ""


def _owner(meta: dict) -> str:
    """The workload that runs this pod. A Deployment's pods belong to a ReplicaSet named
    <deployment>-<pod-template-hash>, so the hash is cut off to give the deployment."""
    for ref in meta.get("ownerReferences") or []:
        owner = ref.get("name", "")
        if ref.get("kind") == "ReplicaSet":
            template_hash = (meta.get("labels") or {}).get("pod-template-hash", "")
            if template_hash and owner.endswith(f"-{template_hash}"):
                return owner[: -len(template_hash) - 1]
            return owner.rsplit("-", 1)[0]
        if owner:
            return owner
    return meta.get("name", "")


def _pod_findings(pods: list[_Pod], changed: set[str], report: SweepReport) -> list[Finding]:
    """One finding per workload. `changed`: workloads whose pod template changed since they were created,
    so their young pods are a new version, not a replacement for a killed pod."""
    found: list[Finding] = []
    for owner, group in _by_owner(pods).items():
        bad = [p for p in group if p.problem]
        restarts = sum(p.restarts for p in group)
        lasts = [p for p in group if p.last_restart_s is not None]
        latest = min(lasts, key=lambda p: p.last_restart_s) if lasts else None
        history = _restart_text(restarts, latest)
        just_replaced = (
            bool(bad)
            and owner not in changed
            and all(p.problem in STARTING and p.age_s is not None and p.age_s < YOUNG_S for p in bad)
        )
        crashing = (
            latest is not None and restarts >= CRASH_RESTARTS and latest.last_restart_s <= CRASH_WINDOW_S
        )
        report.statuses[owner] = "Running"
        if bad and not just_replaced:
            worst = min(bad, key=lambda p: _pod_rank(p.problem))
            report.statuses[owner] = worst.problem or "Running"
            text = f"{worst.problem} now: {len(bad)}/{len(group)} pods not ready"
            if worst.problem in IMAGE_REASONS and worst.images:
                text += f"; image {', '.join(worst.images)}"
            if worst.detail and worst.problem != "CrashLoopBackOff":  # its message is only kubelet's back-off
                text += f"; {_short(worst.detail)}"
            text += history
            finding = Finding(owner, worst.problem or "NotReady", text, True, _pod_rank(worst.problem))
            if all(p.problem == "NotReady" and p.unready_s is not None for p in bad):
                finding.started_s = max(p.unready_s for p in bad)  # up, but failing its readiness probe
            found.append(finding)
        elif crashing:  # up right now, but restarting again and again: a crash or a failing liveness probe
            report.statuses[owner] = "Restarting"
            found.append(Finding(owner, "restarting", f"restarting now{history}", True, 0))
        elif just_replaced:
            young = min(p.age_s or 0 for p in bad)
            found.append(
                Finding(
                    owner, "starting", f"a pod was replaced {_ago(young)} ago and is still starting", False
                )
            )
        elif restarts:
            found.append(Finding(owner, "restarted", f"past only: all pods ready now{history}", False, 20))
    return found


def _restart_text(restarts: int, latest: _Pod | None) -> str:
    """ "; 5 restarts, last 40s ago; last exit OOMKilled (exit 137, memory limit 64Mi)" or ""."""
    if not restarts or latest is None:
        return ""
    text = f"; {restarts} restart{'s' if restarts != 1 else ''}, last {_ago(latest.last_restart_s)} ago"
    if latest.last_exit:
        text += f"; last exit {latest.last_exit}"
        if latest.last_exit.startswith("OOMKilled") and latest.limits:
            text = text[:-1] + f", memory limit {', '.join(latest.limits)})"
    return text


def _pod_rank(problem: str | None) -> int:
    return POD_RANK.get((problem or "").removeprefix("Init:"), 5)


def _by_owner(pods: list[_Pod]) -> dict[str, list[_Pod]]:
    groups: dict[str, list[_Pod]] = {}
    for pod in pods:
        groups.setdefault(pod.owner, []).append(pod)
    return groups


def _requests(containers: list[dict]) -> dict[str, tuple[float, str]]:
    """What the pod's containers request together: {"cpu": (100.0, "100")}. A resource some container
    requests in a form this can't read is left out, so it is never compared wrongly."""
    out: dict[str, tuple[float, str]] = {}
    for resource in ("cpu", "memory"):
        written = [
            str(asked)
            for c in containers
            if (asked := ((c.get("resources") or {}).get("requests") or {}).get(resource)) is not None
        ]
        amounts = [_quantity(w) for w in written]
        if written and all(a is not None for a in amounts):
            out[resource] = (sum(a for a in amounts if a is not None), " + ".join(written))
    return out


def _quantity(text: str) -> float | None:
    """A Kubernetes quantity as a number: "500m" -> 0.5, "64Mi" -> 67108864; None when unreadable."""
    match = QUANTITY.fullmatch(str(text).strip())
    if not match or match.group(2) not in UNITS:
        return None
    return float(match.group(1)) * UNITS[match.group(2)]


# ---------- workloads ----------


@dataclass
class _Workload:
    kind: str
    name: str
    desired: int
    available: int
    conditions: dict[str, dict]
    template_labels: dict[str, str]
    revision: int
    rolled_out_s: float | None
    template: dict = field(default_factory=dict)  # the spec of the pods it makes
    applied_replicas: int | None = None  # spec.replicas as last applied (kubectl apply), if recorded


def _workload(item: dict, now: datetime) -> _Workload:
    meta, spec, status = item.get("metadata") or {}, item.get("spec") or {}, item.get("status") or {}
    kind = item.get("kind", "")
    if kind == "DaemonSet":
        desired = int(status.get("desiredNumberScheduled") or 0)
        available = int(status.get("numberAvailable") or 0)
    else:
        desired = int(spec["replicas"]) if spec.get("replicas") is not None else 1
        available = int(status.get("availableReplicas", status.get("readyReplicas")) or 0)
    conditions = {c.get("type", ""): c for c in status.get("conditions") or []}
    revision = (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision", "1")
    progressing = conditions.get("Progressing") or {}
    return _Workload(
        kind=kind,
        name=meta.get("name", ""),
        desired=desired,
        available=available,
        conditions=conditions,
        template_labels=((spec.get("template") or {}).get("metadata") or {}).get("labels") or {},
        revision=int(revision) if str(revision).isdigit() else 1,
        rolled_out_s=_age(progressing.get("lastUpdateTime"), now),
        template=(spec.get("template") or {}).get("spec") or {},
        applied_replicas=_applied_replicas(meta),
    )


def _applied_replicas(meta: dict) -> int | None:
    """spec.replicas in the kubectl.kubernetes.io/last-applied-configuration annotation: the count it was
    set up with, which a scale to 0 doesn't change. None when it isn't recorded."""
    raw = (meta.get("annotations") or {}).get("kubectl.kubernetes.io/last-applied-configuration")
    try:
        replicas = (json.loads(raw).get("spec") or {}).get("replicas") if raw else None
    except (ValueError, AttributeError):
        return None
    return replicas if isinstance(replicas, int) and not isinstance(replicas, bool) else None


def _workload_findings(workloads: list[_Workload], pods: list[_Pod], report: SweepReport) -> list[Finding]:
    """What the workload objects say that the pods can't: no pods wanted, none created, a stuck rollout."""
    found: list[Finding] = []
    owners = {p.owner for p in pods}
    for w in workloads:
        report.replicas[w.name] = w.desired
        failure = w.conditions.get("ReplicaFailure") or {}
        progressing = w.conditions.get("Progressing") or {}
        if w.desired == 0 and w.kind != "DaemonSet":
            report.statuses[w.name] = "ScaledToZero"
            found.append(
                Finding(w.name, "scaled_to_zero", "scaled to 0 replicas now: no pods run it", True, 2)
            )
        elif failure.get("status") == "True":
            report.statuses.setdefault(w.name, "ReplicaFailure")
            message = _short(failure.get("message") or failure.get("reason") or "")
            found.append(Finding(w.name, "replica_failure", f"cannot create pods now: {message}", True, 3))
        elif progressing.get("status") == "False" and progressing.get("reason") == "ProgressDeadlineExceeded":
            message = _short(progressing.get("message") or "")
            found.append(Finding(w.name, "rollout_stuck", f"rollout stuck now: {message}", True, 6))
        elif w.available < w.desired and w.name not in owners:
            report.statuses[w.name] = "NoPods"
            text = f"{w.available}/{w.desired} replicas available now and no pods exist"
            found.append(Finding(w.name, "replicas_unavailable", text, True, 3))
    return found


# ---------- services ----------


def _service_findings(services: list[dict], pods: list[_Pod], workloads: list[_Workload]) -> list[Finding]:
    """A service that selects no pod at all, or sends traffic to a port its pods don't declare."""
    found: list[Finding] = []
    for svc in services:
        meta, spec = svc.get("metadata") or {}, svc.get("spec") or {}
        name, selector = meta.get("name", ""), spec.get("selector") or {}
        if not selector or spec.get("type") == "ExternalName":
            continue  # its endpoints are kept by hand or it points outside: nothing to compare
        chosen = [p for p in pods if _matches(selector, p.labels)]
        if not chosen:
            if any(_matches(selector, w.template_labels) for w in workloads):
                continue  # the selector is right; the pods are gone, and the workload line says why
            text = f"no endpoints now: the service selects {_labels(selector)}, which no pod has"
            closest = _closest_labels(selector, pods)
            if closest:
                text += f" (closest: {closest})"
            found.append(Finding(name, "no_endpoints", text, True, 4))
            continue
        declared = set().union(*(p.ports for p in chosen))
        numbers = {v for v in declared if isinstance(v, int)}
        if not numbers:
            continue  # the pods declare no ports, so there is nothing to check the target against
        for port in spec.get("ports") or []:
            target = port.get("targetPort", port.get("port"))
            if target is not None and target not in declared:
                text = (
                    f"service port {port.get('port')} sends traffic to port {target}, but its pods "
                    f"declare only port {', '.join(str(n) for n in sorted(numbers))} now"
                )
                found.append(Finding(name, "port_mismatch", text, True, 4))
    return found


def _matches(selector: dict[str, str], labels: dict[str, str]) -> bool:
    return bool(selector) and all(labels.get(k) == v for k, v in selector.items())


def _labels(selector: dict[str, str]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(selector.items()))


def _closest_labels(selector: dict[str, str], pods: list[_Pod]) -> str:
    """The pod label nearest to a selector value no pod has: app=frontned -> app=frontend."""
    for key, value in sorted(selector.items()):
        values = sorted({p.labels[key] for p in pods if key in p.labels and p.labels[key] != value})
        close = difflib.get_close_matches(value, values, n=1, cutoff=0.6)
        if close:
            return f"{key}={close[0]}"
    return ""


def _names(services: list[dict]) -> list[str]:
    return [(s.get("metadata") or {}).get("name", "") for s in services]


def _ip_names(services: list[dict], pods: list[_Pod]) -> dict[str, str]:
    """The app's own addresses: each Service's cluster IP -> its name, each pod's IP -> its workload.
    A log line that names one of them is about that component, so it is shown by name, not redacted."""
    names = {p.ip: p.owner for p in pods if p.ip}
    for svc in services:
        address = (svc.get("spec") or {}).get("clusterIP") or ""
        if address and address != "None":  # a headless service has no address of its own
            names[address] = (svc.get("metadata") or {}).get("name", "")
    return names


# ---------- events ----------


def _event_findings(
    events: list[dict],
    pods: list[_Pod],
    known: list[str],
    unhealthy: set[str],
    now: datetime,
    claim_owner: dict[str, str],
) -> list[Finding]:
    """Warning events, one line per component and reason. A warning counts as now only while its
    component is unhealthy now: a pod that is ready again after a burst of noise is past trouble."""
    owner_of = {p.name: p.owner for p in pods}
    groups: dict[tuple[str, str], dict] = {}
    for event in events:
        if event.get("type") != "Warning":
            continue
        involved = event.get("involvedObject") or event.get("regarding") or {}
        component = _component_of(involved, owner_of, known, claim_owner)
        reason = event.get("reason") or "Warning"
        if reason == "BackOff" and component in unhealthy:
            continue  # the pod line already says it is crash-looping
        series = event.get("series") or {}
        seen = _age(
            series.get("lastObservedTime")
            or event.get("lastTimestamp")
            or event.get("eventTime")
            or (event.get("metadata") or {}).get("creationTimestamp"),
            now,
        )
        count = int(series.get("count") or event.get("count") or 1)
        group = groups.setdefault((component, reason), {"count": 0, "seen": None, "message": ""})
        group["count"] += count
        if group["seen"] is None or (seen is not None and seen < group["seen"]):
            group["seen"], group["message"] = seen, event.get("message") or event.get("note") or ""
    found: list[Finding] = []
    for (component, reason), g in groups.items():
        recent = g["seen"] is not None and g["seen"] <= RECENT_S
        now_ = recent and component in unhealthy
        when = f"last seen {_ago(g['seen'])} ago" if g["seen"] is not None else "time unknown"
        text = f"{reason} warning x{g['count']}, {when}: {_short(g['message'])}"
        if not now_:
            text = f"past only: {text}" + ("; healthy now" if recent else "")
        found.append(Finding(component, reason, text, now_, 9 if now_ else 21, tied=True))
    return found


def _component_of(
    involved: dict, owner_of: dict[str, str], known: list[str], claim_owner: dict[str, str]
) -> str:
    """The workload a warning is about. A pod or ReplicaSet that is gone is matched by name prefix; a
    volume claim's warning goes to the workload whose pods mount it."""
    name = involved.get("name", "")
    if involved.get("kind") == "Pod" and name in owner_of:
        return owner_of[name]
    if involved.get("kind") == "PersistentVolumeClaim" and name in claim_owner:
        return claim_owner[name]
    if involved.get("kind") in ("Pod", "ReplicaSet"):
        for workload in known:  # longest names first, so cart-db wins over cart
            if name.startswith(f"{workload}-"):
                return workload
    return name


# ---------- shared ----------


def _capped(found: list[Finding]) -> list[Finding]:
    """Problems now first (worst first), then past ones; at most PER_COMPONENT lines per component."""
    ordered = sorted(found, key=lambda f: (not f.now, f.rank))
    kept: list[Finding] = []
    count: dict[str, int] = {}
    for f in ordered:
        count[f.component] = count.get(f.component, 0) + 1
        if count[f.component] <= PER_COMPONENT:
            kept.append(f)
    return kept[:MAX_LINES]


def _age(stamp: str | None, now: datetime) -> float | None:
    """Seconds since a Kubernetes timestamp ("2026-12-14T09:58:00Z"); None when there is none."""
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return max((now - then).total_seconds(), 0.0)


def _ago(seconds: float | None) -> str:
    if seconds is None:
        return "an unknown time"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def _short(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= MESSAGE_CHARS else one_line[: MESSAGE_CHARS - 3] + "..."


def _some(names: list[str]) -> str:
    """ "geo, rate" or "a, b, c, d and 3 more": names in one line, the rest counted."""
    shown = ", ".join(names[:NAMES_SHOWN])
    return shown + (f" and {len(names) - NAMES_SHOWN} more" if len(names) > NAMES_SHOWN else "")


def _unique(items) -> list:
    return list(dict.fromkeys(i for i in items if i))
