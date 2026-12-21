"""SECOND LOOK: a problem that began moments ago is swept again before it counts (ARGUS_M2_SECOND_LOOK)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from argus.contracts import SemanticContext
from argus.diagnosis.core.config import SECOND_LOOK_SWITCH, DiagnosisConfig
from argus.diagnosis.core.models import Repair
from argus.diagnosis.loop import second_look as look
from argus.diagnosis.loop import sweep
from argus.diagnosis.loop.logs import CURRENT, LOG_SINCE, LOG_TAIL
from argus.diagnosis.loop.second_look import FRESH_S, PASSING_S, second_look, wait_s
from argus.diagnosis.loop.sweep import READS, Finding, run_sweep
from argus.diagnosis.ports.fakes import FakeReadExecutor
from argus.diagnosis.service import diagnose, diagnose_report

NS = "hotel"
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
TIMEOUT = "rpc error: code = Unavailable desc = context deadline exceeded"


def at(seconds: float) -> datetime:
    """NOW plus `seconds` (negative: earlier)."""
    return NOW + timedelta(seconds=seconds)


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def deployment(name: str) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": "1"}},
        "spec": {"replicas": 1, "template": {"metadata": {"labels": {"app": name}}, "spec": {}}},
        "status": {"availableReplicas": 1},
    }


def pod(
    workload: str,
    suffix: str = "x1",
    *,
    unready_since: datetime | None = None,
    ready: str = "False",
    crashing: bool = False,
    restarted_long_ago: bool = False,
) -> dict:
    """A running pod of `workload`. unready_since: its Ready condition turned to `ready` (False: up but
    failing its readiness probe; Unknown: its node stopped reporting) then."""
    status: dict = {"name": workload, "ready": True, "restartCount": 0, "state": {"running": {}}}
    condition = {"type": "Ready", "status": "True"}
    if unready_since is not None:
        status["ready"] = False
        condition = {"type": "Ready", "status": ready, "lastTransitionTime": stamp(unready_since)}
    if restarted_long_ago:
        status["restartCount"] = 1
        status["lastState"] = {
            "terminated": {"reason": "Error", "exitCode": 1, "finishedAt": stamp(at(-900))}
        }
    if crashing:
        status.update(ready=False, restartCount=5, state={"waiting": {"reason": "CrashLoopBackOff"}})
        status["lastState"] = {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": stamp(at(-20))}}
        condition = {"type": "Ready", "status": "False"}
    return {
        "kind": "Pod",
        "metadata": {
            "name": f"{workload}-5c8f9d-{suffix}",
            "creationTimestamp": stamp(at(-3600)),
            "labels": {"app": workload},
            "ownerReferences": [{"kind": "ReplicaSet", "name": f"{workload}-5c8f9d"}],
        },
        "spec": {"containers": [{"name": workload, "image": f"{workload}:1.0"}]},
        "status": {"phase": "Running", "conditions": [condition], "containerStatuses": [status]},
    }


def unhealthy(workload: str, last: datetime) -> dict:
    """A readiness probe failing on the workload's pod (a warning event)."""
    return {
        "kind": "Event",
        "type": "Warning",
        "reason": "Unhealthy",
        "message": "Readiness probe failed: context deadline exceeded",
        "count": 4,
        "lastTimestamp": stamp(last),
        "involvedObject": {"kind": "Pod", "name": f"{workload}-5c8f9d-x1"},
    }


def logs_of(workload: str) -> str:
    return CURRENT.format(
        pod=f"{workload}-5c8f9d-x1", ns=NS, container=workload, tail=LOG_TAIL, since=LOG_SINCE
    )


def logged(*lines: tuple[datetime, str]) -> str:
    return "".join(f"{when.strftime('%Y-%m-%dT%H:%M:%S.%f')}789Z ERR {text}\n" for when, text in lines)


def cluster(pods=(), events=(), logs: dict[str, str] | None = None, workloads=("geo", "rate")) -> dict:
    """The sweep's reads answering from these objects, and each workload's logs (none logged: empty)."""

    def as_list(items) -> str:
        return json.dumps({"kind": "List", "items": list(items)})

    objects = {"pods": pods, "workloads": [deployment(w) for w in workloads], "events": events}
    outputs = {command.format(ns=NS): as_list(objects.get(what, ())) for what, command in READS.items()}
    outputs.update({logs_of(w): "" for w in workloads})
    outputs.update({logs_of(w): text for w, text in (logs or {}).items()})
    return outputs


class World:
    """A cluster that changes while M2 waits: `first` answers the first sweep, `then` every read after."""

    def __init__(self, monkeypatch, first: dict, then: dict) -> None:
        self.now = NOW
        self.pauses: list[float] = []
        self.outputs = dict(first)
        self.then = then
        self.reads = FakeReadExecutor(self.outputs)
        monkeypatch.setattr(sweep, "now_utc", lambda: self.now)
        monkeypatch.setattr(look, "pause", self.pause)

    def pause(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += timedelta(seconds=seconds)
        self.outputs.clear()
        self.outputs.update(self.then)

    def look(self, logs: bool = True):
        return second_look(self.reads, run_sweep(self.reads, NS, logs=logs), logs=logs)


def now_lines(report) -> list[str]:
    return [f.line() for f in report.findings if f.now]


HEALTHY = [pod("geo"), pod("rate")]


# ---------- noise passes, a fault stays ----------


def test_errors_that_began_moments_ago_and_stopped_by_the_second_look_are_past_only(monkeypatch):
    # Noise slowed rate for a while: geo, its caller, logged timeouts from 40 s ago until 5 s ago.
    burst = logged((at(-40), TIMEOUT), (at(-20), TIMEOUT), (at(-5), TIMEOUT))
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": burst}), cluster(HEALTHY, logs={"geo": burst}))
    report = world.look()
    assert world.pauses == [PASSING_S - 40 + FRESH_S]  # until a 2.5-minute burst would be over, plus a minute
    assert now_lines(report) == []
    assert [f.line() for f in report.findings] == [
        f"geo: past only, gone at a second look 2m later: error in its logs: ERR {TIMEOUT} (x3, last 5s ago)"
    ]
    assert report.second_look == {
        "after_s": 170,
        "checked": [f"geo: error in its logs now: ERR {TIMEOUT} (x3, last 5s ago)"],
        "passed": [report.findings[0].line()],
    }


def test_errors_still_logged_at_the_second_look_stay_a_problem_now(monkeypatch):
    # A fault injected 30 s before M2 began: just as new, but geo keeps logging it.
    first = logged((at(-30), TIMEOUT), (at(-2), TIMEOUT))
    later = logged((at(-30), TIMEOUT), (at(-2), TIMEOUT), (at(160), TIMEOUT))  # 10 s before the second look
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": first}), cluster(HEALTHY, logs={"geo": later}))
    report = world.look()
    assert world.pauses == [PASSING_S - 30 + FRESH_S]
    assert now_lines(report) == [f"geo: error in its logs now: ERR {TIMEOUT} (x2, last 2s ago)"]
    assert report.second_look["passed"] == []


def test_an_error_last_logged_more_than_a_minute_before_the_second_look_has_passed(monkeypatch):
    first = logged(
        (at(-30), TIMEOUT),
    )
    later = logged((at(-30), TIMEOUT), (at(170 - FRESH_S - 1), TIMEOUT))  # 61 s before the second look
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": first}), cluster(HEALTHY, logs={"geo": later}))
    assert now_lines(world.look()) == []


def test_an_error_logged_exactly_a_minute_before_the_second_look_still_counts(monkeypatch):
    first = logged(
        (at(-30), TIMEOUT),
    )
    later = logged((at(-30), TIMEOUT), (at(180 - FRESH_S), TIMEOUT))
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": first}), cluster(HEALTHY, logs={"geo": later}))
    assert len(now_lines(world.look())) == 1


def test_pods_that_became_not_ready_moments_ago_and_are_ready_again_passed_with_their_warning(monkeypatch):
    # 50% packet loss failed geo's readiness probe 30 s ago; by the second look it is ready again.
    first = cluster([pod("geo", unready_since=at(-30)), pod("rate")], events=[unhealthy("geo", at(-10))])
    world = World(monkeypatch, first, cluster(HEALTHY, events=[unhealthy("geo", at(-10))]))
    report = world.look(logs=False)
    assert world.pauses == [PASSING_S - 30 + FRESH_S]
    assert now_lines(report) == []
    assert [f.line().split(": ")[1] for f in report.findings] == [
        "past only, gone at a second look 3m later",
        "past only, gone at a second look 3m later",
    ]
    assert report.statuses["geo"] == "Running"  # the context shows geo up, as the second sweep saw it
    assert report.merge(SemanticContext()).failing_services == []


def test_pods_still_not_ready_at_the_second_look_stay_a_problem_now(monkeypatch):
    stuck = [pod("geo", unready_since=at(-30)), pod("rate")]
    world = World(monkeypatch, cluster(stuck), cluster(stuck))
    report = world.look(logs=False)
    assert now_lines(report) == ["geo: NotReady now: 1/1 pods not ready"]
    assert report.merge(SemanticContext()).failing_services == ["geo"]


def test_pods_that_got_worse_by_the_second_look_stay_a_problem_now(monkeypatch):
    first = cluster([pod("geo", unready_since=at(-30)), pod("rate")])
    world = World(monkeypatch, first, cluster([pod("geo", crashing=True), pod("rate")]))
    assert now_lines(world.look(logs=False)) == ["geo: NotReady now: 1/1 pods not ready"]


# ---------- when M2 looks again, and when it doesn't ----------


def test_old_trouble_and_no_trouble_need_no_second_look(monkeypatch):
    errors = logged((at(-400), TIMEOUT), (at(-3), TIMEOUT))  # going on for almost 7 minutes
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": errors}), {})
    report = world.look()
    assert world.pauses == []
    assert len(now_lines(report)) == 1
    assert report.second_look == {"after_s": 0, "checked": [], "passed": []}
    quiet = World(monkeypatch, cluster(HEALTHY), {})
    assert quiet.look().second_look["checked"] == [] and quiet.pauses == []


def test_new_errors_on_a_component_with_a_lasting_problem_need_no_second_look(monkeypatch):
    errors = logged(
        (at(-30), TIMEOUT),
    )
    pods = [pod("geo", unready_since=at(-600)), pod("rate")]  # not ready for 10 minutes: not new
    world = World(monkeypatch, cluster(pods, logs={"geo": errors}), {})
    report = world.look()
    assert world.pauses == []
    assert [f.signal for f in report.findings if f.now] == ["NotReady", "log_error"]


def test_a_crashed_runs_errors_and_errors_without_a_time_are_never_new(monkeypatch):
    assert not look.is_new(Finding("geo", "log_error", "x", True))  # no time: can't be new
    assert not look.is_new(Finding("geo", "log_error", "x", False, started_s=10))  # past already
    assert look.is_new(Finding("geo", "log_error", "x", True, started_s=PASSING_S - 1))
    assert not look.is_new(Finding("geo", "log_error", "x", True, started_s=PASSING_S))


def test_the_wait_counts_from_the_first_sweep_and_follows_the_newest_problem(monkeypatch):
    new = [
        Finding("geo", "log_error", "x", True, started_s=100),
        Finding("rate", "NotReady", "y", True, started_s=20),
    ]
    assert wait_s(new) == PASSING_S - 20 + FRESH_S
    assert (
        wait_s([Finding("geo", "log_error", "x", True, started_s=0)]) == PASSING_S + FRESH_S
    )  # the longest wait
    first = cluster(
        HEALTHY,
        logs={
            "geo": logged(
                (at(-30), TIMEOUT),
            )
        },
    )
    world = World(monkeypatch, first, first)
    report = run_sweep(world.reads, NS, logs=True)
    world.now = at(100)  # the rest of the sweep's work took 100 s
    second_look(world.reads, report, logs=True)
    assert world.pauses == [PASSING_S - 30 + FRESH_S - 100]
    late = World(monkeypatch, first, first)
    report = run_sweep(late.reads, NS, logs=True)
    late.now = at(500)
    second_look(late.reads, report, logs=True)
    assert late.pauses == [0.0]  # never a negative wait


def test_what_the_second_sweep_sees_for_the_first_time_is_left_out(monkeypatch):
    first = cluster(
        HEALTHY,
        logs={
            "geo": logged(
                (at(-30), TIMEOUT),
            )
        },
    )
    then = cluster(
        HEALTHY,
        logs={
            "rate": logged(
                (at(165), "ERR cache miss storm"),
            )
        },
    )
    report = World(monkeypatch, first, then).look()
    assert now_lines(report) == []
    assert [f.component for f in report.findings] == ["geo"]


def test_a_component_the_second_sweep_could_not_read_keeps_its_problems(monkeypatch):
    errors = {
        "geo": logged(
            (at(-30), TIMEOUT),
        )
    }
    no_logs = cluster(HEALTHY)
    del no_logs[logs_of("geo")]  # geo's logs could not be read the second time
    world = World(monkeypatch, cluster(HEALTHY, logs=errors), no_logs)
    assert len(now_lines(world.look())) == 1
    no_pods = cluster(HEALTHY)
    del no_pods[READS["pods"].format(ns=NS)]
    other = World(monkeypatch, cluster([pod("geo", unready_since=at(-30)), pod("rate")]), no_pods)
    assert now_lines(other.look(logs=False)) == ["geo: NotReady now: 1/1 pods not ready"]


def test_only_the_component_whose_problems_passed_changes(monkeypatch):
    first = cluster(
        [pod("geo", unready_since=at(-30)), pod("rate", unready_since=at(-60))],
    )
    then = cluster([pod("geo"), pod("rate", unready_since=at(-60))])
    report = World(monkeypatch, first, then).look(logs=False)
    assert now_lines(report) == ["rate: NotReady now: 1/1 pods not ready"]
    assert report.second_look["checked"] == [
        "geo: NotReady now: 1/1 pods not ready",
        "rate: NotReady now: 1/1 pods not ready",
    ]


def test_a_component_whose_problems_passed_loses_its_repair(monkeypatch):
    first = cluster([pod("geo", unready_since=at(-30)), pod("rate", unready_since=at(-30))])
    world = World(monkeypatch, first, cluster([pod("geo"), pod("rate", unready_since=at(-30))]))
    report = run_sweep(world.reads, NS)
    fix = Repair(command="kubectl rollout restart deployment/geo -n hotel", checked=True, why="test")
    report.repairs = {"geo": fix, "rate": fix}
    second_look(world.reads, report, logs=False)
    assert list(report.repairs) == ["rate"]


def test_the_second_sweeps_reads_are_recorded(monkeypatch):
    first = cluster(
        HEALTHY,
        logs={
            "geo": logged(
                (at(-30), TIMEOUT),
            )
        },
    )
    report = World(monkeypatch, first, first).look()
    whats = [r["what"] for r in report.reads]
    assert whats[:8] == list(READS)
    assert whats[10:18] == [f"again: {what}" for what in READS]
    assert whats[18:] == ["again: logs", "again: logs"]


# ---------- the switch, and M2 as a whole ----------


def test_the_second_look_is_off_unless_switched_on_and_needs_the_sweep(monkeypatch):
    assert DiagnosisConfig(sweep=True).second_look is False
    monkeypatch.setenv(SECOND_LOOK_SWITCH, "on")
    assert DiagnosisConfig(sweep=True).second_look is True
    with pytest.raises(ValueError, match="turn ARGUS_M2_SWEEP on too"):
        DiagnosisConfig()
    monkeypatch.setenv(SECOND_LOOK_SWITCH, "twice")
    with pytest.raises(ValueError, match="must be on or off"):
        DiagnosisConfig(sweep=True)


def test_m2_no_longer_blames_a_caller_for_a_burst_of_noise(monkeypatch):
    burst = logged((at(-40), TIMEOUT), (at(-5), TIMEOUT))
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": burst}), cluster(HEALTHY, logs={"geo": burst}))
    on = DiagnosisConfig(namespace=NS, sweep=True, sweep_logs=True, second_look=True)
    off = DiagnosisConfig(namespace=NS, sweep=True, sweep_logs=True)
    blamed = diagnose_report(SemanticContext(), config=off, reads=world.reads)
    assert world.pauses == []
    assert blamed["candidates"][0]["service"] == "geo"
    cleared = diagnose_report(SemanticContext(), config=on, reads=world.reads)
    assert world.pauses == [PASSING_S - 40 + FRESH_S]
    assert "geo" not in [c["service"] for c in cleared["candidates"] if c["role"] == "origin"]


def test_the_trajectory_records_the_switch_and_the_second_look(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_M2_TRAJECTORY", "on")
    burst = logged((at(-40), TIMEOUT), (at(-5), TIMEOUT))
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": burst}), cluster(HEALTHY, logs={"geo": burst}))
    config = DiagnosisConfig(namespace=NS, sweep=True, sweep_logs=True, second_look=True)
    diagnose(SemanticContext(), config=config, reads=world.reads)
    lines = [json.loads(line) for line in (tmp_path / "m2_trajectory.jsonl").read_text().splitlines()]
    assert lines[0]["config"]["second_look"] is True
    swept = lines[1]
    assert swept["now"] == []
    assert swept["second_look"]["after_s"] == 170
    assert swept["second_look"]["passed"] == swept["past"]


# ---------- what makes a problem new, and what counts at the second look ----------


def test_pods_not_ready_count_from_the_one_not_ready_longest(monkeypatch):
    pods = [pod("geo", "a", unready_since=at(-30)), pod("geo", "b", unready_since=at(-400)), pod("rate")]
    world = World(monkeypatch, cluster(pods), {})
    report = world.look(logs=False)
    assert world.pauses == []  # one of geo's pods has been failing for almost 7 minutes
    assert now_lines(report) == ["geo: NotReady now: 2/2 pods not ready"]


def test_a_crash_beside_a_pod_newly_not_ready_is_not_new(monkeypatch):
    pods = [pod("geo", "a", crashing=True), pod("geo", "b", unready_since=at(-30)), pod("rate")]
    world = World(monkeypatch, cluster(pods), {})
    world.look(logs=False)
    assert world.pauses == []


def test_pods_whose_node_stopped_reporting_are_not_new(monkeypatch):
    # Ready turns Unknown when the node is lost: that is not the passing kind of trouble.
    pods = [pod("geo", unready_since=at(-30), ready="Unknown"), pod("rate")]
    world = World(monkeypatch, cluster(pods), {})
    world.look(logs=False)
    assert world.pauses == []


def test_errors_count_from_the_one_logged_longest(monkeypatch):
    errors = logged((at(-400), "ERR cache stale"), (at(-30), TIMEOUT), (at(-3), "ERR cache stale"))
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": errors}), {})
    world.look()
    assert world.pauses == []  # "cache stale" has been logged for almost 7 minutes


def test_at_the_second_look_the_latest_error_decides(monkeypatch):
    first = logged((at(-30), TIMEOUT), (at(-30), "ERR cache stale"))
    # At the second look (NOW+170): the timeout last 100 s ago, "cache stale" 10 s ago: still going.
    later = logged(
        (at(-30), TIMEOUT), (at(-30), "ERR cache stale"), (at(70), TIMEOUT), (at(160), "ERR cache stale")
    )
    world = World(monkeypatch, cluster(HEALTHY, logs={"geo": first}), cluster(HEALTHY, logs={"geo": later}))
    assert len(now_lines(world.look())) == 1


def test_a_past_line_at_the_second_look_does_not_keep_a_problem(monkeypatch):
    first = cluster([pod("geo", unready_since=at(-30)), pod("rate")])
    then = cluster([pod("geo", restarted_long_ago=True), pod("rate")])  # ready, an old restart only
    report = World(monkeypatch, first, then).look(logs=False)
    assert now_lines(report) == []


def test_a_passed_problem_is_listed_after_old_restarts_and_old_warnings(monkeypatch):
    first = cluster([pod("geo", unready_since=at(-30)), pod("rate", restarted_long_ago=True)])
    then = cluster([pod("geo"), pod("rate", restarted_long_ago=True)])
    report = World(monkeypatch, first, then).look(logs=False)
    assert [f.component for f in report.findings] == ["rate", "geo"]
    assert [f.rank for f in report.findings] == [20, 22]


def test_a_problem_the_second_sweep_cuts_from_its_lines_still_lasts(monkeypatch):
    # Eleven workloads crash all along; geo is newly not ready. At the second look a twelfth crashes too,
    # so geo's line is cut from the twelve the sweep keeps, but geo is still not ready.
    crashing = [f"w{i:02}" for i in range(12)]
    names = (*crashing, "geo")
    first = cluster(
        [
            *(pod(w, crashing=True) for w in crashing[:11]),
            pod(crashing[11]),
            pod("geo", unready_since=at(-30)),
        ],
        workloads=names,
    )
    then = cluster(
        [*(pod(w, crashing=True) for w in crashing), pod("geo", unready_since=at(-30))], workloads=names
    )
    world = World(monkeypatch, first, then)
    report = world.look(logs=False)
    assert world.pauses == [PASSING_S - 30 + FRESH_S]
    assert "geo: NotReady now: 1/1 pods not ready" in now_lines(report)


def test_a_new_problem_cut_from_the_first_sweeps_lines_is_not_waited_for(monkeypatch):
    crashing = [f"w{i:02}" for i in range(12)]
    pods = [*(pod(w, crashing=True) for w in crashing), pod("geo", unready_since=at(-30))]
    world = World(monkeypatch, cluster(pods, workloads=(*crashing, "geo")), {})
    report = world.look(logs=False)
    assert world.pauses == []  # geo's line is not among the twelve kept, so it makes no suspect anyway
    assert "geo" not in [f.component for f in report.findings]
