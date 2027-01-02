"""SWEEP: M2's own first look at the app's namespace and the cluster under it (eight reads, plus one log
read per workload with ARGUS_M2_SWEEP_LOGS; plain Python, no LLM)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from argus.contracts import AnomalySignal, SemanticContext, ServiceNode
from argus.diagnosis.core.config import SWEEP_LOGS_SWITCH, SWEEP_SWITCH, DiagnosisConfig
from argus.diagnosis.core.models import Repair
from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.loop import below, sweep
from argus.diagnosis.loop.context_adapter import adapt
from argus.diagnosis.loop.logs import CURRENT, LOG_SINCE, LOG_TAIL, PREVIOUS
from argus.diagnosis.loop.sweep import MAX_LINES, PER_COMPONENT, READS, run_sweep
from argus.diagnosis.ports.base import ReadResult
from argus.diagnosis.ports.fakes import FakeReadExecutor
from argus.diagnosis.service import diagnose, diagnose_report

NS = "hotel"
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    """diagnose() sweeps at the sweep's own clock: fix it, so every age below is exact."""
    monkeypatch.setattr(sweep, "now_utc", lambda: NOW)


def stamp(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def deployment(
    name: str,
    replicas: int = 1,
    available: int | None = None,
    revision: int = 1,
    *,
    kind: str = "Deployment",
    template: dict | None = None,
    applied: int | None = None,
) -> dict:
    """template: its pods' spec; applied: spec.replicas as `kubectl apply` last recorded it."""
    annotations = {"deployment.kubernetes.io/revision": str(revision)}
    if applied is not None:
        last = {"kind": kind, "metadata": {"name": name}, "spec": {"replicas": applied}}
        annotations["kubectl.kubernetes.io/last-applied-configuration"] = json.dumps(last)
    return {
        "kind": kind,
        "metadata": {"name": name, "annotations": annotations},
        "spec": {
            "replicas": replicas,
            "template": {"metadata": {"labels": {"app": name}}, "spec": template or {}},
        },
        "status": {"availableReplicas": replicas if available is None else available},
    }


def pod(
    workload: str,
    suffix: str = "x1",
    *,
    age: float = 3600,
    ready: bool = True,
    phase: str = "Running",
    waiting: tuple[str, str] | None = None,
    last: tuple[str, int, float] | None = None,
    restarts: int = 0,
    ports: tuple[int, ...] = (8080,),
    memory: str | None = None,
    image: str | None = None,
    unscheduled: str | None = None,
    deleting: bool = False,
    spec: dict | None = None,
) -> dict:
    """A pod of the Deployment `workload`: owned by its ReplicaSet <workload>-5c8f9d.

    waiting: (reason, message) of its container now; last: (reason, exit code, seconds ago) of the
    container's previous run; unscheduled: the scheduler's message when no node can take it;
    spec: more of the pod's spec (nodeName, tolerations, nodeSelector, affinity, volumes).
    """
    state: dict = {"waiting": {"reason": waiting[0], "message": waiting[1]}} if waiting else {"running": {}}
    container_status: dict = {"name": workload, "ready": ready, "restartCount": restarts, "state": state}
    if last:
        reason, code, ago = last
        container_status["lastState"] = {
            "terminated": {"reason": reason, "exitCode": code, "finishedAt": stamp(ago)}
        }
    conditions = [{"type": "Ready", "status": "True" if ready else "False"}]
    if unscheduled:
        conditions.append(
            {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": unscheduled}
        )
    container: dict = {
        "name": workload,
        "image": image or f"{workload}:1.0",
        "ports": [{"containerPort": p} for p in ports],
    }
    if memory:
        container["resources"] = {"limits": {"memory": memory}}
    meta: dict = {
        "name": f"{workload}-5c8f9d-{suffix}",
        "creationTimestamp": stamp(age),
        "labels": {"app": workload, "pod-template-hash": "5c8f9d"},
        "ownerReferences": [{"kind": "ReplicaSet", "name": f"{workload}-5c8f9d"}],
    }
    if deleting:
        meta["deletionTimestamp"] = stamp(5)
    return {
        "kind": "Pod",
        "metadata": meta,
        "spec": {"containers": [container], **(spec or {})},
        "status": {
            "phase": phase,
            "conditions": conditions,
            "containerStatuses": [] if unscheduled else [container_status],
        },
    }


def service(name: str, selector: dict | None = None, port: int = 80, target: int = 8080) -> dict:
    return {
        "kind": "Service",
        "metadata": {"name": name},
        "spec": {"selector": selector or {"app": name}, "ports": [{"port": port, "targetPort": target}]},
    }


def event(kind: str, name: str, reason: str, message: str, seconds_ago: float, count: int = 1) -> dict:
    return {
        "kind": "Event",
        "type": "Warning",
        "reason": reason,
        "message": message,
        "count": count,
        "lastTimestamp": stamp(seconds_ago),
        "involvedObject": {"kind": kind, "name": name},
    }


def node(
    name: str = "kind-worker",
    *,
    ready: bool = True,
    why: tuple[str, str] = ("", ""),
    pressure: tuple[str, ...] = (),
    taints: tuple[dict, ...] = (),
    labels: dict | None = None,
    cordoned: bool = False,
    cpu: str = "8",
    memory: str = "16Gi",
) -> dict:
    """A node. why: (reason, message) of its Ready condition; pressure: conditions that are True."""
    conditions = [
        {"type": "Ready", "status": "True" if ready else "Unknown", "reason": why[0], "message": why[1]}
    ]
    conditions += [
        {"type": c, "status": "True", "reason": f"KubeletHas{c}", "message": f"kubelet has {c}"}
        for c in pressure
    ]
    return {
        "kind": "Node",
        "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name, **(labels or {})}},
        "spec": {"taints": list(taints), **({"unschedulable": True} if cordoned else {})},
        "status": {"conditions": conditions, "allocatable": {"cpu": cpu, "memory": memory, "pods": "110"}},
    }


CONTROL_PLANE = node(
    "kind-control-plane",
    taints=({"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"},),
    labels={"node-role.kubernetes.io/control-plane": ""},
)


def policy(
    name: str, selector: dict, *, ingress=None, egress=None, types=("Ingress",), age: float = 240
) -> dict:
    spec: dict = {"podSelector": selector, "policyTypes": list(types)}
    if ingress is not None:
        spec["ingress"] = ingress
    if egress is not None:
        spec["egress"] = egress
    return {
        "kind": "NetworkPolicy",
        "metadata": {"name": name, "creationTimestamp": stamp(age)},
        "spec": spec,
    }


def claim(
    name: str, *, phase: str = "Bound", storage_class: str | None = "standard", volume: str = ""
) -> dict:
    spec: dict = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}
    if storage_class is not None:
        spec["storageClassName"] = storage_class
    if volume:
        spec["volumeName"] = volume
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name},
        "spec": spec,
        "status": {"phase": phase},
    }


def volume(name: str, *, hostname: str) -> dict:
    """A bound local volume that can be used only on node `hostname`."""
    term = {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In", "values": [hostname]}]}
    return {
        "kind": "PersistentVolume",
        "metadata": {"name": name},
        "spec": {
            "storageClassName": "standard",
            "capacity": {"storage": "1Gi"},
            "accessModes": ["ReadWriteOnce"],
            "nodeAffinity": {"required": {"nodeSelectorTerms": [term]}},
        },
        "status": {"phase": "Bound"},
    }


def storage_class(name: str = "standard", *, default: bool = True, waits: bool = True) -> dict:
    annotations = {"storageclass.kubernetes.io/is-default-class": "true"} if default else {}
    return {
        "kind": "StorageClass",
        "metadata": {"name": name, "annotations": annotations},
        "provisioner": "rancher.io/local-path",
        "volumeBindingMode": "WaitForFirstConsumer" if waits else "Immediate",
    }


def mounts(claim_name: str) -> dict:
    """A pod spec part that mounts the volume claim `claim_name`."""
    return {"volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": claim_name}}]}


def cluster(
    pods=(),
    workloads=(),
    services=(),
    events=(),
    *,
    nodes=(),
    policies=(),
    claims=(),
    volumes=(),
    more: dict | None = None,
) -> FakeReadExecutor:
    """The eight sweep reads answering from these objects, plus any `more` command -> output."""

    def as_list(items) -> str:
        return json.dumps({"apiVersion": "v1", "kind": "List", "items": list(items)})

    objects = {
        "pods": pods,
        "workloads": workloads,
        "services": services,
        "events": events,
        "policies": policies,
        "claims": claims,
        "nodes": nodes,
        "volumes": volumes,
    }
    outputs = {READS[what].format(ns=NS): as_list(items) for what, items in objects.items()}
    return FakeReadExecutor({**outputs, **(more or {})})


def lines(report, now: bool = True) -> list[str]:
    return [f.line() for f in report.findings if f.now == now]


def crash_looping_geo() -> dict:
    """geo's container keeps dying: its memory limit is too low."""
    return pod(
        "geo",
        ready=False,
        waiting=("CrashLoopBackOff", "back-off 5m0s restarting failed container=geo"),
        last=("OOMKilled", 137, 40),
        restarts=5,
        memory="64Mi",
    )


# ---------- the reads ----------


def test_every_sweep_read_is_read_only():
    assert all(is_read_only(command.format(ns=NS)) for command in READS.values())


def test_failed_and_unreadable_reads_are_noted_and_skipped():
    report = run_sweep(FakeReadExecutor({READS["pods"].format(ns=NS): "not json"}), NS, NOW)
    assert report.findings == []
    assert [(r["what"], r["ok"]) for r in report.reads] == [
        ("pods", False),
        ("workloads", False),
        ("services", False),
        ("events", False),
        ("policies", False),
        ("claims", False),
        ("nodes", False),
        ("volumes", False),
    ]
    assert report.reads[0]["note"] == "unreadable output (not a JSON list)"
    assert report.reads[1]["note"] == "unavailable"  # what the fake cluster says for an unknown read
    assert report.note() == "M2's sweep of hotel: 0/8 reads ok, 0 problem(s) now, 0 in the past only"


# ---------- pods: what is wrong now, with the values ----------


def test_a_crash_loop_from_too_little_memory_is_one_line_with_the_values():
    report = run_sweep(
        cluster(pods=[crash_looping_geo()], workloads=[deployment("geo", available=0)]), NS, NOW
    )
    assert lines(report) == [
        "geo: CrashLoopBackOff now: 1/1 pods not ready; 5 restarts, last 40s ago; "
        "last exit OOMKilled (exit 137, memory limit 64Mi)"
    ]
    assert report.statuses["geo"] == "CrashLoopBackOff"


def test_a_wrong_image_names_the_image():
    rate = pod(
        "rate",
        ready=False,
        waiting=("ImagePullBackOff", 'Back-off pulling image "rate:v9.9"'),
        image="rate:v9.9",
    )
    report = run_sweep(cluster(pods=[rate]), NS, NOW)
    assert lines(report) == [
        'rate: ImagePullBackOff now: 1/1 pods not ready; image rate:v9.9; Back-off pulling image "rate:v9.9"'
    ]


def test_a_config_error_and_an_unschedulable_pod_say_why():
    profile = pod(
        "profile", ready=False, waiting=("CreateContainerConfigError", 'configmap "profile-env" not found')
    )
    taint = "0/4 nodes are available: 4 node(s) had untolerated taint {dedicated: infra}."
    search = pod("search", ready=False, phase="Pending", unscheduled=taint)
    report = run_sweep(cluster(pods=[profile, search]), NS, NOW)
    assert lines(report) == [
        'profile: CreateContainerConfigError now: 1/1 pods not ready; configmap "profile-env" not found',
        f"search: Unschedulable now: 1/1 pods not ready; {taint}",
    ]


def test_restarting_again_and_again_while_up_is_a_problem_now():
    # e.g. a liveness probe that kills a healthy container: up at this moment, restarted 4 times lately
    profile = pod("profile", restarts=4, last=("Error", 137, 50))
    report = run_sweep(cluster(pods=[profile]), NS, NOW)
    assert lines(report) == ["profile: restarting now; 4 restarts, last 50s ago; last exit Error (exit 137)"]
    assert report.statuses["profile"] == "Restarting"


# ---------- noise: what passed is reported as past, never as a suspect ----------


def test_a_pod_noise_just_replaced_is_not_a_suspect():
    # Noise killed user's pod: the old one is on its way out, its replacement is 30 s old and starting.
    old = pod("user", "old", ready=False, deleting=True)
    young = pod("user", "new", age=30, ready=False)
    report = run_sweep(cluster(pods=[old, young], workloads=[deployment("user", available=0)]), NS, NOW)
    assert report.now() == []
    assert lines(report, now=False) == ["user: a pod was replaced 30s ago and is still starting"]


def test_a_young_pod_of_a_changed_deployment_is_a_suspect():
    # The same young pod, but the deployment's pod template changed: the new version is what can't start.
    young = pod("user", age=30, ready=False)
    report = run_sweep(
        cluster(pods=[young], workloads=[deployment("user", available=0, revision=2)]), NS, NOW
    )
    assert lines(report) == ["user: NotReady now: 1/1 pods not ready"]


def test_old_restarts_on_a_healthy_pod_are_past_only():
    report = run_sweep(cluster(pods=[pod("user", restarts=1, last=("Error", 1, 720))]), NS, NOW)
    assert report.now() == []
    assert lines(report, now=False) == [
        "user: past only: all pods ready now; 1 restart, last 12m ago; last exit Error (exit 1)"
    ]


def test_a_warning_on_a_component_that_is_healthy_now_is_past_only():
    # 50% packet loss for two minutes (noise) fails geo's probes; geo is ready again now.
    timeout = "Readiness probe failed: Get http://10.244.1.5:8080/health: context deadline exceeded"
    events = [
        event("Pod", "geo-5c8f9d-x1", "Unhealthy", timeout, 30, count=4),
        event("Pod", "rate-7d4b2c-gone", "Unhealthy", timeout, 900),  # a pod that no longer exists
    ]
    workloads = [deployment("geo"), deployment("rate")]
    report = run_sweep(cluster(pods=[pod("geo")], workloads=workloads, events=events), NS, NOW)
    assert report.now() == []
    assert lines(report, now=False) == [
        f"geo: past only: Unhealthy warning x4, last seen 30s ago: {timeout}; healthy now",
        f"rate: past only: Unhealthy warning x1, last seen 15m ago: {timeout}",
    ]


def test_a_recent_warning_on_a_component_unhealthy_now_adds_its_message():
    probe = "Readiness probe failed: HTTP probe failed with statuscode: 404"
    profile = pod("profile", age=600, ready=False)
    events = [event("Pod", "profile-5c8f9d-x1", "Unhealthy", probe, 20, count=30)]
    workloads = [deployment("profile", available=0)]
    report = run_sweep(cluster(pods=[profile], workloads=workloads, events=events), NS, NOW)
    assert lines(report) == [
        "profile: NotReady now: 1/1 pods not ready",
        f"profile: Unhealthy warning x30, last seen 20s ago: {probe}",
    ]


def test_back_off_warnings_are_left_to_the_pod_line():
    events = [event("Pod", "geo-5c8f9d-x1", "BackOff", "Back-off restarting failed container", 10, count=12)]
    report = run_sweep(cluster(pods=[crash_looping_geo()], events=events), NS, NOW)
    assert [f.signal for f in report.findings] == ["CrashLoopBackOff"]


# ---------- workloads and services ----------


def test_scaled_to_zero_blames_the_deployment_not_the_service_selector():
    report = run_sweep(
        cluster(workloads=[deployment("recommendation", replicas=0)], services=[service("recommendation")]),
        NS,
        NOW,
    )
    assert lines(report) == ["recommendation: scaled to 0 replicas now: no pods run it"]


def test_a_service_that_selects_no_pod_names_the_nearest_label():
    report = run_sweep(
        cluster(
            pods=[pod("frontend")],
            workloads=[deployment("frontend")],
            services=[service("frontend", {"app": "frontned"})],
        ),
        NS,
        NOW,
    )
    assert lines(report) == [
        "frontend: no endpoints now: the service selects app=frontned, which no pod has "
        "(closest: app=frontend)"
    ]


def test_a_service_sending_traffic_to_a_port_its_pods_do_not_declare():
    report = run_sweep(
        cluster(pods=[pod("search", ports=(8082,))], services=[service("search", target=8083)]), NS, NOW
    )
    assert lines(report) == [
        "search: service port 80 sends traffic to port 8083, but its pods declare only port 8082 now"
    ]


def test_pods_that_declare_no_ports_are_not_judged_on_ports():
    report = run_sweep(
        cluster(pods=[pod("search", ports=())], services=[service("search", target=8083)]), NS, NOW
    )
    assert report.findings == []


# ---------- how much the context gets ----------


def test_one_component_gets_at_most_three_lines():
    geo = pod("geo", ready=False, waiting=("ImagePullBackOff", "back-off"))
    warnings = [event("Pod", "geo-5c8f9d-x1", f"Reason{i}", "m", 10) for i in range(5)]
    report = run_sweep(cluster(pods=[geo], events=warnings), NS, NOW)
    assert [f.signal for f in report.findings] == ["ImagePullBackOff", "Reason0", "Reason1"]
    assert PER_COMPONENT == 3


def test_at_most_twelve_lines_and_problems_now_come_first():
    broken = [pod(f"svc{i:02}", ready=False, waiting=("ImagePullBackOff", "back-off")) for i in range(13)]
    report = run_sweep(cluster(pods=[pod("user", restarts=1, last=("Error", 1, 720)), *broken]), NS, NOW)
    assert len(report.findings) == MAX_LINES == 12
    assert all(f.now for f in report.findings)


# ---------- merge: the sweep joins M1's context ----------


def test_merge_puts_the_sweep_first_and_keeps_everything_m1_sent():
    m1 = SemanticContext(
        anomalies=["cart: log_error (dial tcp: connection refused)"],
        nodes=[ServiceNode(name="geo", k8s_status="Running")],
        failing_services=["cart"],
        notes="from M1",
    )
    report = run_sweep(
        cluster(pods=[crash_looping_geo()], workloads=[deployment("geo", available=0)]), NS, NOW
    )
    merged = report.merge(m1)
    assert merged.anomalies[0].startswith("geo: CrashLoopBackOff now")
    assert merged.anomalies[-1] == "cart: log_error (dial tcp: connection refused)"
    assert merged.failing_services == ["cart", "geo"]
    assert {n.name: n.k8s_status for n in merged.nodes} == {"geo": "CrashLoopBackOff"}  # live state wins
    assert [(s.service, s.source, s.name) for s in merged.kept_signals] == [
        ("geo", "k8s", "CrashLoopBackOff")
    ]
    assert merged.notes == "from M1; M2's sweep of hotel: 8/8 reads ok, 1 problem(s) now, 0 in the past only"


def test_merge_keeps_m1_signal_lines_when_m1_sent_no_anomaly_lines():
    signal = AnomalySignal(
        service="cart", source="log", name="log_error", timestamp=NOW, evidence="CART_ADDR not set"
    )
    report = run_sweep(cluster(pods=[crash_looping_geo()]), NS, NOW)
    symptoms = adapt(report.merge(SemanticContext(kept_signals=[signal])), NS).symptoms
    assert symptoms == [report.findings[0].line(), "cart: log_error (CART_ADDR not set)"]


def test_past_trouble_is_shown_but_makes_no_suspect():
    report = run_sweep(cluster(pods=[pod("user", restarts=1, last=("Error", 1, 720))]), NS, NOW)
    merged = report.merge(SemanticContext())
    assert merged.anomalies == lines(report, now=False) and merged.failing_services == []
    assert merged.kept_signals == []


# ---------- below the app: nodes ----------

KUBELET_DOWN = ("NodeStatusUnknown", "Kubelet stopped posting node status.")


def stuck(workload: str = "geo", spec: dict | None = None, message: str = "0/2 nodes are available") -> dict:
    """A pod of `workload` that the scheduler can't place."""
    return pod(workload, ready=False, phase="Pending", unscheduled=message, spec=spec)


def test_a_node_that_is_not_ready_is_a_suspect_while_it_runs_the_apps_pods():
    down = node(ready=False, why=KUBELET_DOWN)
    report = run_sweep(cluster(pods=[pod("geo", spec={"nodeName": "kind-worker"})], nodes=[down]), NS, NOW)
    assert lines(report) == [
        "kind-worker: node NotReady now: Kubelet stopped posting node status (NodeStatusUnknown); "
        "it runs 1 of this namespace's pods (geo)"
    ]
    assert report.kinds == {"kind-worker": "Node"}  # so an answer about it names a Node, with no namespace
    assert report.merge(SemanticContext()).failing_services == ["kind-worker"]


def test_a_node_that_is_not_ready_is_a_suspect_while_the_apps_pods_wait_for_a_node():
    unreachable = {"key": "node.kubernetes.io/unreachable", "effect": "NoSchedule"}
    down = node(ready=False, why=KUBELET_DOWN, taints=(unreachable,))
    report = run_sweep(cluster(pods=[stuck()], nodes=[down]), NS, NOW)
    assert lines(report)[0] == (
        "kind-worker: node NotReady now: Kubelet stopped posting node status (NodeStatusUnknown); "
        "1 of this namespace's pods wait for a node (geo)"
    )
    # Kubernetes' own unreachable taint is not repeated: "NotReady" already says it.
    assert "geo: no node can take its pods now: node kind-worker: NotReady" in lines(report)


def test_a_node_under_pressure_that_runs_none_of_the_apps_pods_blames_nothing():
    busy = node("kind-worker2", pressure=("DiskPressure",))
    report = run_sweep(
        cluster(pods=[pod("geo", spec={"nodeName": "kind-worker"})], nodes=[node(), busy]), NS, NOW
    )
    assert lines(report) == []
    assert lines(report, now=False) == [
        "kind-worker2: node DiskPressure now: kubelet has DiskPressure (KubeletHasDiskPressure), "
        "but it runs none of this namespace's pods"
    ]


def test_a_pod_bound_to_a_node_that_does_not_exist_is_a_suspect_even_when_young():
    lost = pod("geo", age=30, ready=False, phase="Pending", spec={"nodeName": "kind-worker9"})
    report = run_sweep(cluster(pods=[lost], nodes=[node()]), NS, NOW)
    assert lines(report) == [
        "geo: NodeNotFound now: 1/1 pods not ready; bound to node kind-worker9, which does not exist"
    ]
    # Without the node list nothing proves the node is gone: a young pod still looks just replaced.
    unknown = run_sweep(cluster(pods=[lost]), NS, NOW)
    assert lines(unknown) == [] and lines(unknown, now=False) == [
        "geo: a pod was replaced 30s ago and is still starting"
    ]


# ---------- below the app: why no node takes a pod ----------

TAINTED = node(taints=({"key": "sre-fault", "value": "blocked", "effect": "NoSchedule"},))
TOLERATES_DUMMY = {
    "tolerations": [
        {"key": "dummy-key", "operator": "Exists", "effect": "NoSchedule"},
        # Kubernetes adds this one to every pod: it is not the pod's own, so it isn't listed.
        {
            "key": "node.kubernetes.io/not-ready",
            "operator": "Exists",
            "effect": "NoExecute",
            "tolerationSeconds": 300,
        },
    ]
}


def test_an_untolerated_taint_is_named_with_the_pods_own_tolerations():
    report = run_sweep(cluster(pods=[stuck(spec=TOLERATES_DUMMY)], nodes=[CONTROL_PLANE, TAINTED]), NS, NOW)
    placed = [f for f in report.findings if f.signal == "untolerated_taint"]
    assert [f.line() for f in placed] == [
        "geo: no node can take its pods now: node kind-worker: taint sre-fault=blocked:NoSchedule not "
        "tolerated; its pods tolerate only dummy-key:NoSchedule"
    ]
    assert placed[0].now
    # The control-plane node refuses app pods by design, so it isn't named while another node exists.
    assert not any("kind-control-plane" in line for line in lines(report))


ON_NODE_9 = {
    "nodeSelectorTerms": [
        {
            "matchExpressions": [
                {"key": "kubernetes.io/hostname", "operator": "In", "values": ["kind-worker9"]}
            ]
        }
    ]
}
TOO_BIG = [{"name": "geo", "image": "geo:1.0", "resources": {"requests": {"cpu": "100", "memory": "1Gi"}}}]


@pytest.mark.parametrize(
    ("spec", "reason", "signal"),
    [
        ({"nodeSelector": {"disktype": "ssd"}}, "no label disktype=ssd", "node_selector_mismatch"),
        (
            {"affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": ON_NODE_9}}},
            "node affinity kubernetes.io/hostname In [kind-worker9] not met",
            "node_affinity_mismatch",
        ),
        ({"containers": TOO_BIG}, "cpu 8 allocatable, its pods request 100", "too_big_for_nodes"),
    ],
)
def test_why_no_node_takes_the_pods_names_the_exact_values(spec, reason, signal):
    report = run_sweep(cluster(pods=[stuck(spec=spec)], nodes=[CONTROL_PLANE, node()]), NS, NOW)
    placed = [f.line() for f in report.findings if f.signal == signal]
    assert placed == [f"geo: no node can take its pods now: node kind-worker: {reason}"]


def test_cordoned_and_unready_nodes_are_named_by_their_state_not_by_kubernetes_own_taints():
    cordoned = node(
        cordoned=True, taints=({"key": "node.kubernetes.io/unschedulable", "effect": "NoSchedule"},)
    )
    down = node(
        "kind-worker2", ready=False, taints=({"key": "node.kubernetes.io/not-ready", "effect": "NoSchedule"},)
    )
    report = run_sweep(cluster(pods=[stuck()], nodes=[cordoned, down]), NS, NOW)
    placed = [f.line() for f in report.findings if f.signal == "nodes_cordoned"]
    assert placed == [
        "geo: no node can take its pods now: node kind-worker: cordoned; node kind-worker2: NotReady"
    ]


TOLERATES_FAULT = {"tolerations": [{"key": "sre-fault", "operator": "Equal", "value": "blocked"}]}


@pytest.mark.parametrize(
    ("spec", "nodes"),
    [
        (None, [TAINTED, node("kind-worker2")]),  # kind-worker2 is free of taints and labels
        (TOLERATES_FAULT, [TAINTED]),  # the pods tolerate the only node's taint
    ],
)
def test_when_some_node_passes_every_check_the_schedulers_own_message_speaks_alone(spec, nodes):
    # The pods wait for room on a node that would take them, which only the scheduler can see.
    full = stuck(spec=spec, message="0/2 nodes are available: 1 Insufficient memory")
    report = run_sweep(cluster(pods=[full], nodes=nodes), NS, NOW)
    assert [f.signal for f in report.findings] == ["Unschedulable"]


@pytest.mark.parametrize(
    ("toleration", "tolerated"),
    [
        ({"key": "sre-fault", "operator": "Equal", "value": "blocked", "effect": "NoSchedule"}, True),
        ({"key": "sre-fault", "operator": "Exists"}, True),
        ({"operator": "Exists"}, True),  # no key: every taint
        ({"key": "sre-fault", "operator": "Equal", "value": "open", "effect": "NoSchedule"}, False),
        ({"key": "sre-fault", "operator": "Exists", "effect": "NoExecute"}, False),
        ({"key": "dummy-key", "operator": "Exists", "effect": "NoSchedule"}, False),
    ],
)
def test_a_toleration_matches_a_taint_by_kubernetes_rules(toleration, tolerated):
    assert (
        below.tolerates(toleration, {"key": "sre-fault", "value": "blocked", "effect": "NoSchedule"})
        is tolerated
    )


# ---------- below the app: network policies ----------

GEO_ONLY = {"matchLabels": {"app": "geo"}}


def test_a_policy_that_blocks_all_incoming_traffic_is_put_on_the_workload_it_cuts_off():
    deny = policy("deny-geo", GEO_ONLY, ingress=[])
    workloads = [deployment("geo"), deployment("frontend")]
    report = run_sweep(
        cluster(pods=[pod("geo"), pod("frontend")], workloads=workloads, policies=[deny]), NS, NOW
    )
    assert lines(report) == [
        "geo: network policy deny-geo blocks all incoming traffic to its pods now (created 4m ago)"
    ]
    assert report.kinds["geo"] == "Deployment"


def test_a_policy_over_the_whole_namespace_is_a_component_of_its_own():
    deny = policy("deny-all", {}, egress=[], types=("Egress",))
    report = run_sweep(cluster(pods=[pod("geo"), pod("frontend")], policies=[deny]), NS, NOW)
    assert lines(report) == [
        "deny-all: network policy that blocks all outgoing traffic from the pods it selects now, DNS "
        "included; it selects every pod in the namespace (created 4m ago)"
    ]
    assert report.kinds["deny-all"] == "NetworkPolicy"


def test_a_policy_over_more_than_three_workloads_is_a_component_of_its_own():
    not_frontend = {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["frontend"]}]}
    deny = policy("backend-deny", not_frontend, ingress=[])
    pods = [pod(name) for name in ("geo", "rate", "user", "profile", "frontend")]
    report = run_sweep(cluster(pods=pods, policies=[deny]), NS, NOW)
    assert lines(report) == [
        "backend-deny: network policy that blocks all incoming traffic to the pods it selects now; it "
        "selects the pods of 4 workloads (geo, rate, user, profile) (created 4m ago)"
    ]


def test_a_policy_that_lets_in_only_callers_no_pod_has_names_the_nearest_label():
    misspelt = policy(
        "allow-frontend",
        GEO_ONLY,
        ingress=[{"from": [{"podSelector": {"matchLabels": {"app": "frontned"}}}]}],
    )
    report = run_sweep(cluster(pods=[pod("geo"), pod("frontend")], policies=[misspelt]), NS, NOW)
    assert lines(report) == [
        "geo: network policy allow-frontend lets in only traffic from pods with app=frontned, which no pod "
        "has now (closest: app=frontend) (created 4m ago)"
    ]


def test_a_policy_that_lets_in_only_a_port_the_pods_do_not_serve_on():
    rule = {
        "from": [{"podSelector": {"matchLabels": {"app": "frontend"}}}],
        "ports": [{"protocol": "TCP", "port": 9999}],
    }
    report = run_sweep(
        cluster(
            pods=[pod("geo", ports=(8083,)), pod("frontend")],
            policies=[policy("allow-9999", GEO_ONLY, ingress=[rule])],
        ),
        NS,
        NOW,
    )
    assert lines(report) == [
        "geo: network policy allow-9999 lets in only port 9999, but its pods serve on port 8083 now "
        "(created 4m ago)"
    ]


def test_a_policy_that_lets_pods_out_only_to_one_port_blocks_dns():
    only_mongo = policy(
        "only-mongo", GEO_ONLY, egress=[{"ports": [{"protocol": "TCP", "port": 27017}]}], types=("Egress",)
    )
    report = run_sweep(cluster(pods=[pod("geo")], policies=[only_mongo]), NS, NOW)
    assert lines(report) == [
        "geo: network policy only-mongo lets its pods send traffic only to port 27017 now, so DNS (port 53) "
        "is blocked (created 4m ago)"
    ]


def test_a_policy_that_lets_callers_in_or_applies_to_no_app_pod_is_not_judged():
    # A port range that holds the pods' port 8080 lets callers in.
    callers = {
        "from": [{"podSelector": {"matchLabels": {"app": "frontend"}}}],
        "ports": [{"port": 8000, "endPort": 8100}],
    }
    allow = policy(
        "allow-frontend",
        GEO_ONLY,
        ingress=[callers],
        egress=[{"ports": [{"protocol": "UDP", "port": 53}]}],
        types=("Ingress", "Egress"),
    )
    # Pods of another namespace: this read can't see them, so it can't say they don't exist.
    prometheus = {
        "namespaceSelector": {"matchLabels": {"name": "monitoring"}},
        "podSelector": {"matchLabels": {"app": "prometheus"}},
    }
    monitoring = policy("from-monitoring", GEO_ONLY, ingress=[{"from": [prometheus]}])
    elsewhere = policy("deny-search", {"matchLabels": {"app": "search"}}, ingress=[])
    report = run_sweep(
        cluster(pods=[pod("geo"), pod("frontend")], policies=[allow, monitoring, elsewhere]), NS, NOW
    )
    assert report.findings == []


# ---------- below the app: storage ----------


def waiting_for(claim_name: str, **kwargs) -> dict:
    """A pod of geo that mounts `claim_name` and isn't running."""
    return pod("geo", ready=False, phase="Pending", spec=mounts(claim_name), **kwargs)


def test_a_volume_claim_that_does_not_exist_is_put_on_the_workload_that_mounts_it():
    report = run_sweep(cluster(pods=[waiting_for("geo-data")], volumes=[storage_class()]), NS, NOW)
    assert lines(report)[0] == "geo: its pods mount volume claim geo-data, which does not exist"
    # If the claims couldn't be read, nothing proves it is missing.
    unread = cluster(pods=[waiting_for("geo-data")], more={READS["claims"].format(ns=NS): "forbidden"})
    assert not [f for f in run_sweep(unread, NS, NOW).findings if f.signal == "claim_missing"]


@pytest.mark.parametrize(
    ("storage", "classes", "line"),
    [
        (
            "fast",
            [storage_class()],
            "geo: volume claim geo-data is Pending now (storage class fast, 1Gi, ReadWriteOnce): "
            "storage class fast does not exist",
        ),
        (
            None,
            [storage_class(default=False)],
            "geo: volume claim geo-data is Pending now (the default storage class, 1Gi, ReadWriteOnce): the "
            "cluster has no default storage class",
        ),
        (
            "",
            [storage_class()],
            "geo: volume claim geo-data is Pending now (no storage class, 1Gi, ReadWriteOnce): "
            "it needs a free volume made by hand, and none fits",
        ),
    ],
)
def test_a_pending_claim_says_why_when_the_reads_show_it(storage, classes, line):
    pending = claim("geo-data", phase="Pending", storage_class=storage)
    report = run_sweep(cluster(pods=[waiting_for("geo-data")], claims=[pending], volumes=classes), NS, NOW)
    assert lines(report)[0] == line


def test_a_pending_claim_without_the_storage_read_says_only_what_is_known():
    pending = claim("geo-data", phase="Pending", storage_class="fast")
    reads = cluster(
        pods=[waiting_for("geo-data")], claims=[pending], more={READS["volumes"].format(ns=NS): "forbidden"}
    )
    assert lines(run_sweep(reads, NS, NOW))[0] == (
        "geo: volume claim geo-data is Pending now (storage class fast, 1Gi, ReadWriteOnce)"
    )


def test_a_claim_that_waits_for_its_pod_to_be_placed_is_not_blamed():
    # The class binds a volume only once the pod has a node; the pod's node selector is the real problem.
    pod_ = stuck(spec={**mounts("geo-data"), "nodeSelector": {"disktype": "ssd"}})
    report = run_sweep(
        cluster(
            pods=[pod_],
            claims=[claim("geo-data", phase="Pending")],
            volumes=[storage_class()],
            nodes=[node()],
        ),
        NS,
        NOW,
    )
    signals = [f.signal for f in report.findings]
    assert "claim_pending" not in signals and "node_selector_mismatch" in signals


def test_a_lost_claim_names_its_volume():
    lost = claim("geo-data", phase="Lost", volume="pv-geo")
    report = run_sweep(
        cluster(pods=[waiting_for("geo-data")], claims=[lost], volumes=[storage_class()]), NS, NOW
    )
    assert lines(report)[0] == "geo: volume claim geo-data is Lost now: its volume pv-geo is gone"


@pytest.mark.parametrize(
    ("nodes", "where"),
    [
        ([node()], "nodes with kubernetes.io/hostname In [kind-worker9], and no node has that now"),
        ([node(), node("kind-worker9", ready=False)], "node kind-worker9 (NotReady) now"),
    ],
)
def test_a_volume_that_only_a_missing_or_unready_node_can_use(nodes, where):
    affinity = "0/1 nodes are available: 1 node(s) had volume node affinity conflict."
    bound = claim("geo-data", volume="pv-geo")
    reads = cluster(
        pods=[stuck(spec=mounts("geo-data"), message=affinity)],
        claims=[bound],
        volumes=[volume("pv-geo", hostname="kind-worker9"), storage_class()],
        nodes=nodes,
    )
    conflicts = [f.line() for f in run_sweep(reads, NS, NOW).findings if f.signal == "volume_node_conflict"]
    assert conflicts == [
        f"geo: volume claim geo-data is bound to volume pv-geo, which can be used only on {where}"
    ]


def test_a_one_writer_claim_mounted_by_two_workloads_is_named_on_the_one_that_fails():
    crashing = pod(
        "mongodb-geo",
        ready=False,
        waiting=("CrashLoopBackOff", "back-off"),
        restarts=4,
        last=("Error", 100, 30),
        spec=mounts("geo-data"),
    )
    healthy = pod("mongodb-geo-copy", spec=mounts("geo-data"))
    report = run_sweep(
        cluster(pods=[crashing, healthy], claims=[claim("geo-data")], volumes=[storage_class()]), NS, NOW
    )
    shared = [f.line() for f in report.findings if f.signal == "claim_shared"]
    assert shared == [
        "mongodb-geo: volume claim geo-data (ReadWriteOnce) is also mounted by the pods of mongodb-geo-copy"
    ]


def test_a_volume_claims_warning_goes_to_the_workload_that_mounts_it():
    failed = event(
        "PersistentVolumeClaim", "geo-data", "ProvisioningFailed", 'storageclass "fast" not found', 30
    )
    pending = claim("geo-data", phase="Pending", storage_class="fast")
    reads = cluster(
        pods=[waiting_for("geo-data")], claims=[pending], volumes=[storage_class()], events=[failed]
    )
    assert 'geo: ProvisioningFailed warning x1, last seen 30s ago: storageclass "fast" not found' in lines(
        run_sweep(reads, NS, NOW)
    )


# ---------- in diagnose(): ARGUS_M2_SWEEP ----------


def _hotel(more: dict | None = None) -> FakeReadExecutor:
    """geo crash-loops on too little memory; noise just replaced user's pod; frontend is fine."""
    return cluster(
        pods=[crash_looping_geo(), pod("user", age=30, ready=False), pod("frontend")],
        workloads=[deployment("geo", available=0), deployment("user", available=0), deployment("frontend")],
        services=[service("geo"), service("user"), service("frontend")],
        more=more,
    )


GEO_DESCRIBE = "kubectl describe pods -n hotel -l app=geo"
OOM_DESCRIBE = "Last State:  Terminated\n  Reason:  OOMKilled\n  Exit Code:  137"


def test_the_sweep_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().sweep is False
    monkeypatch.setenv(SWEEP_SWITCH, "on")
    assert DiagnosisConfig().sweep is True
    assert DiagnosisConfig(sweep=False).sweep is False  # code wins


def test_with_m1_off_the_sweep_gives_m2_something_to_diagnose():
    # A SREGym run with ARGUS_M1 off: M2 gets an empty context. Without the sweep it has nothing to test.
    empty = SemanticContext(notes="ARGUS_M1 is off: stand-in context, nothing from telemetry")
    reads = _hotel({GEO_DESCRIBE: OOM_DESCRIBE})
    assert diagnose(empty, config=DiagnosisConfig(namespace=NS), reads=reads).hypotheses == []
    top = diagnose(empty, config=DiagnosisConfig(namespace=NS, sweep=True), reads=reads).hypotheses[0]
    assert top.root_cause.startswith("geo [resources]") and top.probability >= 0.80
    assert "user" not in top.root_cause  # the pod noise replaced is not blamed


def test_a_crash_the_sweep_sees_becomes_the_origin_below_m1s_failing_caller():
    # M1 saw frontend failing and knows frontend calls geo; the sweep sees geo crash-looping now.
    m1 = SemanticContext(
        services=["frontend", "geo"],
        dependencies=[("frontend", "geo")],
        failing_services=["frontend"],
        entry_point="frontend",
    )
    before = diagnose_report(m1, config=DiagnosisConfig(namespace=NS), reads=_hotel())["candidates"][0]
    after = diagnose_report(m1, config=DiagnosisConfig(namespace=NS, sweep=True), reads=_hotel())[
        "candidates"
    ][0]
    assert (before["service"], before["role"]) == ("frontend", "origin")
    assert (after["service"], after["role"]) == ("geo", "origin")


def test_the_trajectory_records_what_the_sweep_read_and_found(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_M2_TRAJECTORY", "on")
    diagnose(SemanticContext(), config=DiagnosisConfig(namespace=NS, sweep=True), reads=_hotel())
    lines_ = [json.loads(line) for line in (tmp_path / "m2_trajectory.jsonl").read_text().splitlines()]
    assert [line["event"] for line in lines_][:2] == ["start", "sweep"]
    assert (lines_[0]["config"]["sweep"], lines_[0]["config"]["sweep_logs"]) == (True, False)
    swept = lines_[1]
    assert [r["ok"] for r in swept["reads"]] == [True] * 8
    assert [line.split(":")[0] for line in swept["now"]] == ["geo"]
    assert swept["past"] == ["user: a pod was replaced 30s ago and is still starting"]
    assert swept["repairs"] == {}  # a crash from too little memory: no write the sweep can build


def test_with_the_judge_answer_on_the_taint_and_the_tolerations_reach_the_judge():
    # SREGym's taint fault, as the sweep sees it: geo's pods wait because no node takes them.
    reads = cluster(
        pods=[stuck(spec=TOLERATES_DUMMY)],
        workloads=[deployment("geo", available=0)],
        nodes=[CONTROL_PLANE, TAINTED],
    )
    config = DiagnosisConfig(namespace=NS, sweep=True, judge_answer=True)
    top = diagnose(SemanticContext(), config=config, reads=reads).hypotheses[0]
    assert "Deployment geo in namespace hotel: " in top.root_cause
    assert (
        "geo: no node can take its pods now: node kind-worker: taint sre-fault=blocked:NoSchedule "
        "not tolerated; its pods tolerate only dummy-key:NoSchedule"
    ) in top.evidence[:5]  # what the SREGym agent sends the judge after the root cause


# ---------- logs: ARGUS_M2_SWEEP_LOGS ----------


def logs_of(pod_name: str, container: str, *, previous: bool = False) -> str:
    """The sweep's log read of one container: its recent lines, or its crashed run's."""
    template = PREVIOUS if previous else CURRENT
    return template.format(pod=pod_name, ns=NS, container=container, tail=LOG_TAIL, since=LOG_SINCE)


def logged(*lines: tuple[float, str]) -> str:
    """What `kubectl logs --timestamps` prints: (seconds ago, line) pairs, oldest first."""
    return "\n".join(f"{stamp(ago)} {text}" for ago, text in lines)


GEO_LOGS = logs_of("geo-5c8f9d-x1", "geo")
REFUSED = 'ERR cmd/geo/db.go:31 > query failed: not authorized on geo-db to execute command { find: "geo" }'


def healthy_geo(
    geo_logs: str | None = None, more: dict | None = None, geo: dict | None = None
) -> FakeReadExecutor:
    """geo and frontend run fine by every object; `geo_logs`: what geo's own logs say."""
    return cluster(
        pods=[geo or pod("geo"), pod("frontend")],
        workloads=[deployment("geo"), deployment("frontend")],
        services=[service("geo"), service("frontend")],
        more={**({GEO_LOGS: geo_logs} if geo_logs is not None else {}), **(more or {})},
    )


def test_with_logs_off_the_sweep_reads_no_logs():
    reads = healthy_geo(logged((40, REFUSED)))
    report = run_sweep(reads, NS, NOW)
    assert len(report.reads) == 8 and not [c for c in reads.calls if c.startswith("kubectl logs")]
    assert report.findings == []


def test_errors_logged_now_make_a_workload_that_looks_healthy_a_suspect():
    # A refused login: every object is fine, and only geo's own logs say what is wrong.
    report = run_sweep(healthy_geo(logged((90, REFUSED), (40, REFUSED))), NS, NOW, logs=True)
    assert lines(report) == [
        "geo: error in its logs now: ERR cmd/geo/db.go:31 > query failed: not authorized on geo-db to "
        'execute command { find: "geo" } (x2, last 40s ago)'
    ]
    assert {"what": "logs", "command": GEO_LOGS, "ok": True, "note": ""} in report.reads
    [signal] = report.merge(SemanticContext()).kept_signals
    assert (signal.service, signal.source, signal.name) == ("geo", "log", "log_error")


def test_errors_that_stopped_minutes_ago_are_past_and_blame_nothing():
    restarted_long_ago = pod("geo", restarts=1, last=("Error", 1, 720))
    reads = healthy_geo(logged((400, REFUSED), (300, REFUSED)), geo=restarted_long_ago)
    report = run_sweep(reads, NS, NOW, logs=True)
    assert report.now() == []
    assert lines(report, now=False) == [  # the cluster's own line first
        "geo: past only: all pods ready now; 1 restart, last 12m ago; last exit Error (exit 1)",
        "geo: past only: error in its logs: ERR cmd/geo/db.go:31 > query failed: not authorized on "
        'geo-db to execute command { find: "geo" } (x2, last 5m ago)',
    ]


def test_a_crash_loop_gives_the_lines_logged_before_the_crash():
    crashing = pod(
        "geo", ready=False, waiting=("CrashLoopBackOff", "back-off"), last=("Error", 2, 40), restarts=5
    )
    output = logged((45, "INF main.go:30 > Reading config"), (41, "FTL cmd/geo/main.go:40 > no DB_URL"))
    reads = cluster(
        pods=[crashing],
        workloads=[deployment("geo", available=0)],
        more={logs_of("geo-5c8f9d-x1", "geo", previous=True): output},
    )
    report = run_sweep(reads, NS, NOW, logs=True)
    assert "geo: logged before its last crash: FTL cmd/geo/main.go:40 > no DB_URL (x1)" in lines(report)
    assert [f.signal for f in report.findings] == ["CrashLoopBackOff", "log_fatal"]


def test_a_crash_gives_the_crashed_run_of_the_container_that_crashed_last():
    geo = pod("geo", ready=False, waiting=("CrashLoopBackOff", "back-off"), last=("Error", 2, 40), restarts=5)
    proxy = {
        "name": "proxy",
        "ready": True,
        "restartCount": 1,
        "state": {"running": {}},
        "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": stamp(200)}},
    }
    geo["spec"]["containers"].insert(0, {"name": "proxy", "image": "proxy:1.0"})
    geo["status"]["containerStatuses"].insert(0, proxy)
    reads = cluster(pods=[geo], workloads=[deployment("geo", available=0)])
    run_sweep(reads, NS, NOW, logs=True)
    # This cluster has no logs: the crashed run's read fails, so the run now of the same container follows.
    assert [c for c in reads.calls if c.startswith("kubectl logs")] == [
        logs_of("geo-5c8f9d-x1", "geo", previous=True),
        logs_of("geo-5c8f9d-x1", "geo"),
    ]


def test_pods_that_never_ran_have_no_logs_to_read():
    pulling = pod("geo", ready=False, waiting=("ImagePullBackOff", "Back-off pulling image geo:9.9"))
    waiting = pod("cart", ready=False, phase="Pending", unscheduled="0/2 nodes are available")
    reads = cluster(pods=[pulling, waiting], workloads=[deployment("geo", available=0), deployment("cart")])
    run_sweep(reads, NS, NOW, logs=True)
    assert not [c for c in reads.calls if c.startswith("kubectl logs")]


def test_a_log_read_that_fails_is_noted_and_skipped():
    report = run_sweep(healthy_geo(), NS, NOW, logs=True)  # this fake cluster has no logs to give
    assert {"what": "logs", "command": GEO_LOGS, "ok": False, "note": "unavailable"} in report.reads
    assert report.findings == []


def test_a_failed_log_reads_note_is_cleaned_too():
    class TimingOut:
        """The cluster of healthy_geo(), whose log reads time out on a kubelet's address."""

        def __init__(self) -> None:
            self.cluster = healthy_geo()

        def run(self, command: str) -> ReadResult:
            if command.startswith("kubectl logs"):
                return ReadResult(output="Error from server: dial tcp 10.0.0.9:10250: i/o timeout", ok=False)
            return self.cluster.run(command)

    report = run_sweep(TimingOut(), NS, NOW, logs=True)
    note = "Error from server: dial tcp [ip]:10250: i/o timeout"
    assert {"what": "logs", "command": GEO_LOGS, "ok": False, "note": note} in report.reads


def test_a_workloads_line_shows_its_second_error_and_comes_after_the_clusters_own_lines():
    warmup = "ERR cache warmup error"
    reads = cluster(
        pods=[pod("geo", ready=False)],
        workloads=[deployment("geo", available=0)],
        more={GEO_LOGS: logged((30, warmup), (20, REFUSED))},
    )
    assert lines(run_sweep(reads, NS, NOW, logs=True)) == [
        "geo: NotReady now: 1/1 pods not ready",
        "geo: error in its logs now: ERR cmd/geo/db.go:31 > query failed: not authorized on geo-db to "
        'execute command { find: "geo" } (x1, last 20s ago); also: ERR cache warmup error (x1, last 30s ago)',
    ]


def test_the_workload_whose_errors_started_first_comes_first():
    # Both log errors now. geo's started first: frontend's are likely what geo's failure did to it.
    unavailable = "ERR rpc error: code = Unavailable desc = geo"
    frontend = {logs_of("frontend-5c8f9d-x1", "frontend"): logged((30, unavailable), (5, unavailable))}
    reads = healthy_geo(logged((300, REFUSED), (10, REFUSED)), frontend)
    assert [f.component for f in run_sweep(reads, NS, NOW, logs=True).findings] == ["geo", "frontend"]


def test_a_fatal_error_comes_before_errors_that_started_earlier():
    frontend = {logs_of("frontend-5c8f9d-x1", "frontend"): logged((30, "FTL cannot load templates"))}
    reads = healthy_geo(logged((300, REFUSED), (10, REFUSED)), frontend)
    found = run_sweep(reads, NS, NOW, logs=True).findings
    assert [(f.component, f.signal) for f in found] == [("frontend", "log_fatal"), ("geo", "log_error")]


def test_the_apps_own_addresses_are_its_services_cluster_ips_and_its_pods_ips():
    named, headless = service("geo"), service("mongodb-geo")
    named["spec"]["clusterIP"], headless["spec"]["clusterIP"] = "10.96.0.12", "None"
    running = sweep._pod({**pod("geo"), "status": {**pod("geo")["status"], "podIP": "10.244.0.7"}}, NOW)
    assert sweep._ip_names([named, headless], [running]) == {"10.244.0.7": "geo", "10.96.0.12": "geo"}


@pytest.mark.parametrize(
    "error",
    [
        "ERR failed to connect to mongodb-geo:27017: connection refused",
        "ERR dial tcp 10.96.0.20:27017: connect: connection refused",  # by the Service's cluster IP
    ],
)
def test_a_callers_log_that_names_a_crashing_database_makes_the_database_the_origin(error):
    # Both are suspects now; only geo's own error line says which one waits on the other.
    database = pod(
        "mongodb-geo",
        ready=False,
        waiting=("CrashLoopBackOff", "back-off"),
        last=("Error", 1, 40),
        restarts=5,
    )
    database_service = service("mongodb-geo")
    database_service["spec"]["clusterIP"] = "10.96.0.20"
    reads = cluster(
        pods=[pod("geo"), database],
        workloads=[deployment("geo"), deployment("mongodb-geo", available=0)],
        services=[service("geo"), database_service],
        more={GEO_LOGS: logged((20, error))},
    )
    config = DiagnosisConfig(namespace=NS, sweep=True, sweep_logs=True)
    report = diagnose_report(SemanticContext(), config=config, reads=reads)
    roles = {c["service"]: c["role"] for c in report["candidates"]}
    assert report["candidates"][0]["service"] == "mongodb-geo"
    assert (roles["mongodb-geo"], roles["geo"]) == ("origin", "upstream")
    without_logs = diagnose_report(
        SemanticContext(), config=DiagnosisConfig(namespace=NS, sweep=True), reads=reads
    )
    assert without_logs["candidates"][0]["service"] == "mongodb-geo"  # alone, the crash was already enough


def test_the_logs_are_off_unless_switched_on_and_need_the_sweep(monkeypatch):
    assert DiagnosisConfig(sweep=True).sweep_logs is False
    monkeypatch.setenv(SWEEP_LOGS_SWITCH, "on")
    assert DiagnosisConfig(sweep=True).sweep_logs is True
    with pytest.raises(ValueError, match="turn ARGUS_M2_SWEEP on too"):
        DiagnosisConfig()  # the sweep is off, so the logs would never be read
    monkeypatch.setenv(SWEEP_LOGS_SWITCH, "yes please")
    with pytest.raises(ValueError, match="must be on or off"):
        DiagnosisConfig(sweep=True)


def test_with_logs_on_m2_finds_a_fault_only_the_logs_show_and_the_judge_reads_them():
    reads = healthy_geo(logged((60, REFUSED), (20, REFUSED)))
    # Without the logs every object looks healthy: M2's top guess points nowhere in particular.
    blind = DiagnosisConfig(namespace=NS, sweep=True, judge_answer=True)
    guess = diagnose(SemanticContext(), config=blind, reads=reads).hypotheses[0]
    assert "Deployment geo " not in guess.root_cause
    assert not [line for line in guess.evidence if "not authorized" in line]
    seeing = DiagnosisConfig(namespace=NS, sweep=True, sweep_logs=True, judge_answer=True)
    top = diagnose(SemanticContext(), config=seeing, reads=reads).hypotheses[0]
    assert "Deployment geo in namespace hotel: " in top.root_cause
    assert "not authorized on geo-db" in top.root_cause  # the template quotes the cluster's line
    assert top.evidence[0].startswith("geo: error in its logs now: ")  # the first line the judge reads


# ---------- repairs: the write that undoes what the sweep saw ----------

OWN_TOLERATION = {"key": "dummy-key", "operator": "Exists", "effect": "NoSchedule"}


def repairs(**objects) -> dict[str, Repair]:
    return run_sweep(cluster(**objects), NS, NOW).repairs


def geo_patch(pod_spec: str) -> str:
    """The command that patches geo's pod template with this JSON (its pods' spec only)."""
    return "kubectl patch deployment geo -n hotel -p '" + '{"spec":{"template":{"spec":' + pod_spec + "}}}'"


def test_an_untolerated_taint_is_repaired_by_tolerating_exactly_that_taint_and_keeping_the_others():
    found = repairs(
        pods=[stuck(spec=TOLERATES_DUMMY)],
        workloads=[deployment("geo", available=0, template={"tolerations": [OWN_TOLERATION]})],
        nodes=[CONTROL_PLANE, TAINTED],
    )
    tolerations = (
        '[{"key":"dummy-key","operator":"Exists","effect":"NoSchedule"},'
        '{"key":"sre-fault","operator":"Equal","value":"blocked","effect":"NoSchedule"}]'
    )
    assert found == {
        "geo": Repair(
            command=geo_patch('{"tolerations":' + tolerations + "}"),
            checked=True,
            why="let geo's pods tolerate sre-fault=blocked:NoSchedule",
        )
    }


def test_a_taint_with_no_value_is_tolerated_with_exists():
    bare = node(taints=({"key": "maintenance", "effect": "NoExecute"},))
    found = repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[bare])
    assert (
        '"tolerations":[{"key":"maintenance","operator":"Exists","effect":"NoExecute"}]'
        in found["geo"].command
    )


def test_a_taint_that_is_not_plain_text_gets_no_command():
    odd = node(taints=({"key": "sre-fault", "value": "x' -n kube-system", "effect": "NoSchedule"},))
    assert repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[odd]) == {}


def test_a_node_selector_label_no_node_has_is_dropped_from_the_pod_template():
    wants = {"nodeSelector": {"disktype": "ssd"}}
    found = repairs(
        pods=[stuck(spec=wants)], workloads=[deployment("geo", available=0, template=wants)], nodes=[node()]
    )
    assert found["geo"] == Repair(
        command=geo_patch('{"nodeSelector":{"disktype":null}}'),
        checked=True,
        why="drop nodeSelector disktype=ssd, which no node has, from geo's pods",
    )


def test_when_every_node_is_cordoned_a_person_is_handed_the_uncordon():
    found = repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[node(cordoned=True)])
    assert found["geo"] == Repair(
        command="kubectl uncordon kind-worker",
        checked=False,
        why="uncordon node kind-worker so it takes geo's pods again",
    )


def test_a_node_that_is_not_ready_or_too_small_gets_no_command():
    down = node(ready=False, why=KUBELET_DOWN)
    assert repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[down]) == {}
    big = stuck(spec={"containers": TOO_BIG})
    assert repairs(pods=[big], workloads=[deployment("geo", available=0)], nodes=[node()]) == {}


@pytest.mark.parametrize(
    "applied, replicas, known",
    [(3, 3, "as it was last applied"), (None, 1, "its count before is not recorded")],
)
def test_a_deployment_scaled_to_zero_is_scaled_back(applied, replicas, known):
    found = repairs(workloads=[deployment("geo", replicas=0, applied=applied)])
    plural = "s" if replicas != 1 else ""
    assert found["geo"] == Repair(
        command=f"kubectl scale deployment geo --replicas={replicas} -n hotel",
        checked=True,
        why=f"scale geo from 0 back to {replicas} replica{plural} ({known})",
    )


def test_a_statefulset_scaled_to_zero_goes_to_a_person():
    found = repairs(workloads=[deployment("mongodb-geo", replicas=0, kind="StatefulSet", applied=1)])
    assert (found["mongodb-geo"].command, found["mongodb-geo"].checked) == (
        "kubectl scale statefulset mongodb-geo --replicas=1 -n hotel",
        False,
    )


def test_a_pod_bound_to_a_missing_node_is_deleted_so_its_workload_makes_a_new_one():
    lost = pod("geo", ready=False, phase="Pending", spec={"nodeName": "kind-worker9"})
    found = repairs(pods=[lost], workloads=[deployment("geo", available=0)], nodes=[node()])
    assert found["geo"] == Repair(
        command="kubectl delete pod geo-5c8f9d-x1 -n hotel",
        checked=True,
        why="delete pod geo-5c8f9d-x1, bound to node kind-worker9 that does not exist; geo makes a new one",
    )
    # When the template itself names the node, a new pod would be bound there too: patch the template.
    pinned = deployment("geo", available=0, template={"nodeName": "kind-worker9"})
    found = repairs(pods=[lost], workloads=[pinned], nodes=[node()])
    assert found["geo"].command == geo_patch('{"nodeName":null}')
    # A pod no workload owns would not come back: nothing is deleted.
    assert repairs(pods=[lost], nodes=[node()]) == {}


def test_a_blocking_network_policy_goes_to_a_person_as_a_delete():
    deny = policy("deny-geo", GEO_ONLY, ingress=[])
    found = repairs(pods=[pod("geo"), pod("frontend")], workloads=[deployment("geo")], policies=[deny])
    assert found["geo"] == Repair(
        command="kubectl delete networkpolicy deny-geo -n hotel",
        checked=False,
        why="delete network policy deny-geo, which cuts geo off",
    )
    whole = policy("deny-all", {}, egress=[], types=("Egress",))
    found = repairs(pods=[pod("geo"), pod("frontend")], policies=[whole])
    assert found["deny-all"].command == "kubectl delete networkpolicy deny-all -n hotel"


def test_a_workloads_worst_problem_with_a_repair_gives_it():
    # geo is crash-looping (no write fixes that) and a policy cuts it off: the policy's delete is its repair.
    crashing = pod(
        "geo", ready=False, waiting=("CrashLoopBackOff", "back-off"), last=("Error", 2, 40), restarts=5
    )
    deny = policy("deny-geo", GEO_ONLY, ingress=[])
    found = repairs(pods=[crashing], workloads=[deployment("geo", available=0)], policies=[deny])
    assert found["geo"].command == "kubectl delete networkpolicy deny-geo -n hotel"


def test_every_repair_is_one_plain_kubectl_write():
    lost = pod("cart", ready=False, phase="Pending", spec={"nodeName": "kind-worker9"})
    found = repairs(
        pods=[stuck(spec=TOLERATES_DUMMY), lost],
        workloads=[
            deployment("geo", available=0),
            deployment("cart", available=0),
            deployment("user", replicas=0),
        ],
        nodes=[TAINTED],
    )
    assert set(found) == {"geo", "cart", "user"}
    for repair in found.values():
        assert repair.command.startswith("kubectl ") and " -n hotel" in repair.command
        assert not is_read_only(repair.command)
        shell = repair.command.split(" -p ")[0]  # a patch's JSON is one quoted argument
        assert not any(c in shell for c in ";|&$`<>'\"\n")


def test_with_tentative_fixes_on_the_taint_repair_goes_to_m3():
    reads = cluster(
        pods=[stuck(spec=TOLERATES_DUMMY)],
        workloads=[deployment("geo", available=0)],
        nodes=[CONTROL_PLANE, TAINTED],
    )
    config = DiagnosisConfig(namespace=NS, sweep=True, tentative_fixes=True)
    writes = [a for a in diagnose(SemanticContext(), config=config, reads=reads).actions if a.is_write]
    assert [a.command.split(" -p ")[0] for a in writes] == ["kubectl patch deployment geo -n hotel"]
    assert "sre-fault" in writes[0].command and "let geo's pods tolerate" in writes[0].rationale


def test_a_workloads_worst_problem_now_gives_its_repair():
    # geo is scaled to 0 and a policy cuts it off too: no pods run, so the scale comes first.
    deny = policy("deny-geo", GEO_ONLY, ingress=[])
    found = repairs(workloads=[deployment("geo", replicas=0, applied=2)], policies=[deny])
    assert found["geo"].command == "kubectl scale deployment geo --replicas=2 -n hotel"


def test_a_daemonsets_pod_on_a_missing_node_gets_no_delete():
    lost = pod("agent", ready=False, phase="Pending", spec={"nodeName": "kind-worker9"})
    assert repairs(pods=[lost], workloads=[deployment("agent", kind="DaemonSet")], nodes=[node()]) == {}


def test_the_pod_deleted_is_the_one_bound_to_the_missing_node():
    lost = pod("geo", "x2", ready=False, phase="Pending", spec={"nodeName": "kind-worker9"})
    found = repairs(pods=[pod("geo", "x1"), lost], workloads=[deployment("geo", replicas=2)], nodes=[node()])
    assert found["geo"].command == "kubectl delete pod geo-5c8f9d-x2 -n hotel"


def test_a_taint_on_a_node_that_is_also_cordoned_is_not_tolerated():
    sre = {"key": "sre-fault", "value": "blocked", "effect": "NoSchedule"}
    both = node(taints=(sre,), cordoned=True)
    assert repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[both]) == {}


def test_the_first_node_by_name_whose_only_obstacle_is_a_taint_is_the_one_tolerated():
    a = node("kind-worker", taints=({"key": "team", "value": "a", "effect": "NoSchedule"},))
    b = node("kind-worker2", taints=({"key": "team", "value": "b", "effect": "NoSchedule"},))
    c = node("kind-worker3", taints=({"key": "team", "value": "c", "effect": "NoSchedule"},))
    found = repairs(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[c, a, b])
    assert found["geo"].why == "let geo's pods tolerate team=a:NoSchedule"


def test_only_the_selector_labels_the_node_lacks_are_dropped():
    wants = {"nodeSelector": {"disktype": "ssd", "kubernetes.io/hostname": "kind-worker"}}
    found = repairs(
        pods=[stuck(spec=wants)], workloads=[deployment("geo", available=0, template=wants)], nodes=[node()]
    )
    assert found["geo"].command == geo_patch('{"nodeSelector":{"disktype":null}}')


def test_a_statefulsets_template_patch_goes_to_a_person():
    found = repairs(
        pods=[stuck("mongodb-geo")],
        workloads=[deployment("mongodb-geo", available=0, kind="StatefulSet")],
        nodes=[TAINTED],
    )
    assert found["mongodb-geo"].command.startswith("kubectl patch statefulset mongodb-geo -n hotel -p ")
    assert found["mongodb-geo"].checked is False


def test_the_trajectory_summary_carries_the_repairs():
    reads = cluster(pods=[stuck()], workloads=[deployment("geo", available=0)], nodes=[node(cordoned=True)])
    summary = run_sweep(reads, NS, NOW).summary()
    assert summary["repairs"] == {
        "geo": {
            "command": "kubectl uncordon kind-worker",
            "checked": False,
            "why": "uncordon node kind-worker so it takes geo's pods again",
        }
    }
