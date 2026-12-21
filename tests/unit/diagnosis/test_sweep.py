"""SWEEP: M2's own first look at the app's namespace (four reads, plain Python, no LLM)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from argus.contracts import AnomalySignal, SemanticContext, ServiceNode
from argus.diagnosis.core.config import SWEEP_SWITCH, DiagnosisConfig
from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.loop import sweep
from argus.diagnosis.loop.context_adapter import adapt
from argus.diagnosis.loop.sweep import MAX_LINES, PER_COMPONENT, READS, run_sweep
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


def deployment(name: str, replicas: int = 1, available: int | None = None, revision: int = 1) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": str(revision)}},
        "spec": {"replicas": replicas, "template": {"metadata": {"labels": {"app": name}}}},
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
) -> dict:
    """A pod of the Deployment `workload`: owned by its ReplicaSet <workload>-5c8f9d.

    waiting: (reason, message) of its container now; last: (reason, exit code, seconds ago) of the
    container's previous run; unscheduled: the scheduler's message when no node can take it.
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
        "spec": {"containers": [container]},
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


def cluster(pods=(), workloads=(), services=(), events=(), more: dict | None = None) -> FakeReadExecutor:
    """The four sweep reads answering from these objects, plus any `more` command -> output."""

    def as_list(items) -> str:
        return json.dumps({"apiVersion": "v1", "kind": "List", "items": list(items)})

    outputs = {
        READS["pods"].format(ns=NS): as_list(pods),
        READS["workloads"].format(ns=NS): as_list(workloads),
        READS["services"].format(ns=NS): as_list(services),
        READS["events"].format(ns=NS): as_list(events),
    }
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
    ]
    assert report.reads[0]["note"] == "unreadable output (not a JSON list)"
    assert report.reads[1]["note"] == "unavailable"  # what the fake cluster says for an unknown read
    assert report.note() == "M2's sweep of hotel: 0/4 reads ok, 0 problem(s) now, 0 in the past only"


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
    assert merged.notes == "from M1; M2's sweep of hotel: 4/4 reads ok, 1 problem(s) now, 0 in the past only"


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
    assert lines_[0]["config"]["sweep"] is True
    swept = lines_[1]
    assert [r["ok"] for r in swept["reads"]] == [True] * 4
    assert [line.split(":")[0] for line in swept["now"]] == ["geo"]
    assert swept["past"] == ["user: a pod was replaced 30s ago and is still starting"]
