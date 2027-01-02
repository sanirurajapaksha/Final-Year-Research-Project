"""verify and Verifier: the steps wired together (plan v5 step 3).

The cluster copy and the effects step are faked here (FakeCopy, fake effects), so these tests run on
any OS. The facts step and Z3 in the sandboxed worker are real. The real copy is tested in
test_cluster_copy.py and test_effects.py (Linux only).
"""

import copy

import pytest

from argus.safety import verify as verify_module
from argus.safety.command.kubectl_ast import ParseError
from argus.safety.effects.cluster_copy import CopyError
from argus.safety.effects.effects import CannotTell, WrongCommand
from argus.safety.effects.user_rules import UserRuleBroken
from argus.safety.rules import Rules, read_rules
from argus.safety.solver.sandbox import SandboxOutcome
from argus.safety.verify import Verifier, decision_for, mark_unread_kinds, reason_for, redacted, verify

# An empty cluster, in the shape effects.cluster_copy.read_snapshot returns.
EMPTY = {"objects": [], "read": [], "unread": {}, "served_by_pods": []}

SCALE = "kubectl scale deployment geo --replicas=0 -n hr"


def geo_app():
    """A deployment geo in namespace hr with one ready pod, and no PodDisruptionBudget."""
    deployment = {
        "kind": "Deployment",
        "metadata": {"name": "geo", "namespace": "hr"},
        "spec": {"replicas": 1, "template": {"metadata": {"labels": {"app": "geo"}}, "spec": {}}},
    }
    replica_set = {
        "kind": "ReplicaSet",
        "metadata": {
            "name": "geo-1",
            "namespace": "hr",
            "ownerReferences": [{"kind": "Deployment", "name": "geo"}],
        },
        "spec": {"replicas": 1},
    }
    pod = {
        "kind": "Pod",
        "metadata": {
            "name": "geo-1-a",
            "namespace": "hr",
            "ownerReferences": [{"kind": "ReplicaSet", "name": "geo-1"}],
        },
        "spec": {},
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
    }
    return {"objects": [deployment, replica_set, pod], "read": [], "unread": {}, "served_by_pods": []}


def replicas_change(after):
    change = {"field": "spec.replicas", "before": 1, "after": after}
    return [{"object": "Deployment hr/geo", "action": "changed", "changes": [change]}]


class FakeCopy:
    """Stands in for ClusterCopy: records what was done to it."""

    made = []
    api_paths = {}

    def __init__(self, bin_dir, work_dir, namespace="default"):
        self.namespace = namespace
        self.incomplete_kinds = set()
        self.unread_kinds = set()
        self.started = 0
        self.stopped = False
        self.running = True
        FakeCopy.made.append(self)

    def start(self):
        self.started = self.started + 1
        return 5

    def load(self, objects):
        return []

    def state(self):
        return {}

    def create_in_rounds(self, objects, uids):
        return []

    def alive(self):
        return self.running

    def stop(self):
        self.stopped = True


@pytest.fixture
def fake_copy(monkeypatch):
    FakeCopy.made = []
    monkeypatch.setattr(verify_module, "ClusterCopy", FakeCopy)
    return FakeCopy


def effects_returning(found, note=""):
    def fake_effects(copy, state, command, missing):
        return found, note

    return fake_effects


def effects_raising(error):
    def fake_effects(copy, state, command, missing):
        raise error

    return fake_effects


# ---- step 0: the pre-filter ----


@pytest.mark.parametrize(
    ("command", "reason_part"),
    [
        ("", "empty command"),
        ("kubectl get pods | grep geo", "shell operator '|'"),
        ("kubectl delete pod $(kubectl get pods -o name)", "command substitution"),
        ("rm -rf /", "not a kubectl command"),
    ],
)
def test_prefilter_rejection_blocks_at_the_prefilter(command, reason_part):
    verdict = verify(command, EMPTY)
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "prefilter"
    assert verdict.reason.startswith("pre-filter: ")
    assert reason_part in verdict.reason
    assert verdict.z3_result is None
    assert verdict.counterexample is None
    assert "prefilter" in verdict.timings_ms


def test_verdict_keeps_the_command_byte_exact():
    command = "kubectl annotate deploy geo -n hr note='a;b|c'"
    assert verify(command, EMPTY).command == command


# ---- the copy ----


def test_without_copy_binaries_the_command_is_blocked():
    verdict = verify(SCALE, EMPTY, copy_bin="")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "effects"
    assert "no copy binaries" in verdict.reason


def test_a_copy_that_does_not_start_blocks_the_command(monkeypatch):
    class BrokenCopy(FakeCopy):
        def start(self):
            raise CopyError("etcd not found in /nowhere")

    monkeypatch.setattr(verify_module, "ClusterCopy", BrokenCopy)
    verdict = verify(SCALE, EMPTY, copy_bin="/nowhere")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "effects"
    assert "could not start" in verdict.reason
    assert "etcd not found" in verdict.reason


def test_one_copy_serves_many_commands_and_its_start_up_times_go_in_the_first_verdict(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning([], "kubectl get only reads"))
    verifier = Verifier(EMPTY, "/bin-dir", namespace="hr")
    first = verifier.check("kubectl get pods -n hr")
    second = verifier.check("kubectl get pods -n hr")
    verifier.stop()
    assert len(fake_copy.made) == 1
    assert fake_copy.made[0].started == 1
    assert fake_copy.made[0].namespace == "hr"
    assert fake_copy.made[0].stopped is True
    assert "copy_start" in first.timings_ms
    assert "copy_start" not in second.timings_ms


def refresh_recorder(calls, error=None):
    """Stands in for refresh: records the two snapshots, then answers or fails."""

    def fake_refresh(copy, old, new, state):
        calls.append((old, new))
        if error is not None:
            raise error
        return {"refreshed": True}

    return fake_refresh


def test_a_running_copy_is_brought_up_to_the_snapshot_before_each_command(fake_copy, monkeypatch):
    calls = []
    monkeypatch.setattr(verify_module, "refresh", refresh_recorder(calls))
    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    verifier = Verifier(EMPTY, "/bin-dir")
    verifier.check(SCALE)
    newer = dict(EMPTY)
    verifier.snapshot = newer
    second = verifier.check(SCALE)
    verifier.check(SCALE)
    assert len(calls) == 2  # none for the first command: its copy is new
    assert calls[0][0] is EMPTY
    assert calls[0][1] is newer
    assert calls[1][0] is newer  # the same snapshot: only a check
    assert calls[1][1] is newer
    assert verifier.state == {"refreshed": True}
    assert "copy_update" in second.timings_ms
    assert len(fake_copy.made) == 1


def test_a_copy_that_cannot_be_updated_is_replaced_by_a_new_one(fake_copy, monkeypatch):
    calls = []
    monkeypatch.setattr(verify_module, "refresh", refresh_recorder(calls, CopyError("Pod hr/a is missing")))
    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    verifier = Verifier(EMPTY, "/bin-dir")
    verifier.check(SCALE)
    verifier.snapshot = dict(EMPTY)
    second = verifier.check(SCALE)
    assert len(fake_copy.made) == 2
    assert fake_copy.made[0].stopped is True
    assert verifier.update_errors == ["CopyError: Pod hr/a is missing"]
    assert second.decision == "APPROVE"  # checked on the new copy
    assert "copy_start" in second.timings_ms


def test_a_copy_that_died_is_replaced_by_a_new_one(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    verifier = Verifier(EMPTY, "/bin-dir")
    verifier.check(SCALE)
    fake_copy.made[0].running = False
    assert verifier.check(SCALE).decision == "APPROVE"
    assert len(fake_copy.made) == 2
    assert fake_copy.made[0].stopped is True


def test_verify_stops_the_copy_after_one_command(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    verify("kubectl get pods -n hr", EMPTY, copy_bin="/bin-dir")
    assert fake_copy.made[0].stopped is True


# ---- step 1: effects ----


def test_a_command_that_changes_nothing_is_approved_with_the_note(fake_copy, monkeypatch):
    note = 'the API server refused it: deployments.apps "nope" not found'
    monkeypatch.setattr(verify_module, "effects", effects_returning([], note))
    verdict = verify("kubectl scale deployment nope --replicas=0 -n hr", EMPTY, copy_bin="/bin-dir")
    assert verdict.decision == "APPROVE"
    assert verdict.z3_result == "unsat"
    assert verdict.stage == "solver"
    assert note in verdict.reason
    assert verdict.effects == []


@pytest.mark.parametrize(
    ("error", "reason_part", "needs_human"),
    [
        (ParseError("unknown flag: --replica"), "kubectl would not accept it", False),
        (WrongCommand("kubectl exec: its change happens inside a container"), "can't tell what", False),
        (CannotTell("a webhook: the copy can't hold it"), "needs a human: can't tell what it changes", True),
    ],
)
def test_effects_it_cannot_work_out_block_at_the_effects_step(
    fake_copy, monkeypatch, error, reason_part, needs_human
):
    monkeypatch.setattr(verify_module, "effects", effects_raising(error))
    verdict = verify(SCALE, EMPTY, copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "effects"
    assert reason_part in verdict.reason
    assert verdict.needs_human is needs_human
    assert verdict.z3_result is None


def test_a_copy_failure_blocks_and_the_next_command_gets_a_fresh_copy(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_raising(CopyError("could not put the copy back")))
    verifier = Verifier(EMPTY, "/bin-dir")
    verdict = verifier.check(SCALE)
    assert verdict.decision == "BLOCK"
    assert verdict.reason.startswith("M3 isn't working: the cluster copy failed: CopyError")
    assert verdict.needs_human is False  # there is nothing to show a person
    assert fake_copy.made[0].stopped is True
    assert verifier.copy is None

    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    assert verifier.check("kubectl get pods").decision == "APPROVE"
    assert len(fake_copy.made) == 2
    verifier.stop()


# ---- steps 2-4: facts, Z3 and the decision ----


def test_facts_it_cannot_read_block_at_the_facts_step(fake_copy, monkeypatch):
    # A safe scale-up, but the snapshot's pod has no readable status.
    app = geo_app()
    app["objects"][2]["status"] = None
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(3)))
    verdict = verify("kubectl scale deployment geo --replicas=3 -n hr", app, copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "facts"
    assert "could not read the facts" in verdict.reason
    assert verdict.needs_human is True
    assert verdict.z3_result is None
    assert verdict.effects == replicas_change(3)


def test_scaling_the_only_ready_pod_away_is_blocked_with_a_counterexample(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(0)))
    verdict = verify(SCALE, geo_app(), copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.z3_result == "sat"
    assert verdict.stage == "solver"
    assert "I1 Deployment hr/geo" in verdict.violated_invariants
    assert verdict.counterexample["I1 Deployment hr/geo"]["replicas after"] == 0
    assert verdict.reason.startswith("breaks ")
    assert verdict.formula is not None
    assert verdict.effects == replicas_change(0)
    for stage in ["prefilter", "effects", "facts", "solver", "z3"]:
        assert stage in verdict.timings_ms


def test_scaling_up_is_approved(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(3)))
    verdict = verify("kubectl scale deployment geo --replicas=3 -n hr", geo_app(), copy_bin="/bin-dir")
    assert verdict.decision == "APPROVE"
    assert verdict.z3_result == "unsat"
    assert verdict.violated_invariants == []
    assert verdict.counterexample is None


def test_a_solver_timeout_blocks_fail_closed(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(3)))

    def timed_out(request, timeout_s, memory_mb):
        return SandboxOutcome(None, "timeout after 5.0 s")

    monkeypatch.setattr(verify_module.sandbox, "run", timed_out)
    verdict = verify("kubectl scale deployment geo --replicas=3 -n hr", geo_app(), copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "solver"
    assert verdict.z3_result is None
    assert "timeout" in verdict.reason
    assert "fail-closed" in verdict.reason
    assert verdict.needs_human is True
    assert verdict.effects == replicas_change(3)  # what the person gets to see


def crashing_geo_app(pods=1):
    """geo_app with `pods` ready pods. The first restarted 4 times, and its runs last a few seconds."""
    app = geo_app()
    deployment, replica_set, pod = app["objects"]
    deployment["spec"]["replicas"] = pods
    for number in range(1, pods):
        other = copy.deepcopy(pod)
        other["metadata"]["name"] = "geo-1-" + str(number)
        app["objects"].append(other)
    last = {"startedAt": "2027-01-02T09:59:00Z", "finishedAt": "2027-01-02T09:59:04Z"}
    container = {"restartCount": 4, "state": {"running": {"startedAt": "2027-01-02T09:59:45Z"}}}
    container["lastState"] = {"terminated": last}
    pod["status"]["containerStatuses"] = [container]
    app["taken_at"] = "2027-01-02T10:00:00Z"
    return app


@pytest.mark.parametrize(
    ("pods", "deleted", "decision", "needs_human"),
    [
        (1, "geo-1-a", "BLOCK", True),  # up: it is the only ready pod; down: nothing to lose
        (2, "geo-1-1", "BLOCK", True),  # the healthy pod goes: is the other one up?
        (3, "geo-1-1", "APPROVE", False),  # a healthy pod stays in both cases
    ],
)
def test_a_human_is_asked_when_it_depends_on_a_pod_that_may_be_crashing(
    fake_copy, monkeypatch, pods, deleted, decision, needs_human
):
    monkeypatch.setattr(
        verify_module, "effects", effects_returning([{"object": "Pod hr/" + deleted, "action": "deleted"}])
    )
    verdict = verify("kubectl delete pod " + deleted + " -n hr", crashing_geo_app(pods), copy_bin="/bin-dir")
    assert (verdict.decision, verdict.needs_human) == (decision, needs_human)
    assert ("Pod hr/geo-1-a" in verdict.reason) is needs_human


def test_a_command_that_is_unsafe_either_way_is_blocked_without_asking(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(0)))
    verdict = verify(SCALE, crashing_geo_app(), copy_bin="/bin-dir")
    assert (verdict.decision, verdict.needs_human) == ("BLOCK", False)
    assert "I1 Deployment hr/geo" in verdict.violated_invariants


@pytest.mark.parametrize(
    ("z3_result", "needs_human"), [("sat", False), ("unsat", False), ("unknown", True), (None, True)]
)
def test_a_human_is_asked_only_when_z3_has_no_answer(fake_copy, monkeypatch, z3_result, needs_human):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(3)))

    def answer(request, timeout_s, memory_mb):
        return SandboxOutcome({"z3_result": z3_result, "violated_invariants": ["I1 a"]})

    monkeypatch.setattr(verify_module.sandbox, "run", answer)
    verdict = verify("kubectl scale deployment geo --replicas=3 -n hr", geo_app(), copy_bin="/bin-dir")
    assert verdict.needs_human is needs_human
    assert verdict.reason.startswith("needs a human: ") is needs_human
    assert verdict.decision == ("APPROVE" if z3_result == "unsat" else "BLOCK")


@pytest.mark.parametrize(
    ("z3_result", "decision"),
    [("unsat", "APPROVE"), ("sat", "BLOCK"), ("unknown", "BLOCK"), (None, "BLOCK"), ("UNSAT", "BLOCK")],
)
def test_only_unsat_approves(z3_result, decision):
    assert decision_for(z3_result) == decision


def test_reason_for_each_solver_answer():
    assert (
        reason_for({"z3_result": "sat", "violated_invariants": ["I1 a", "I3 a"]}, "") == "breaks I1 a, I3 a"
    )
    assert (
        reason_for({"z3_result": "unsat", "checked_invariants": ["I2 a"]}, "")
        == "no rule can break (1 checked)"
    )
    assert "fail-closed" in reason_for({"z3_result": "unknown"}, "")
    assert reason_for({"z3_result": None, "error": "bad fact"}, "") == "solver error: bad fact (fail-closed)"


def test_reason_adds_the_note_rules_broken_before_and_guessed_facts():
    result = {
        "z3_result": "unsat",
        "checked_invariants": ["I1 a"],
        "pre_state_violations": ["I3 a"],
        "missing_facts": ["a: min_replicas"],
    }
    reason = reason_for(result, "the API server refused it")
    assert "; the API server refused it" in reason
    assert "already broken before the command: I3 a" in reason
    assert "Z3 took the worst value: a: min_replicas" in reason


# ---- helpers ----


def test_secret_values_are_hidden_but_the_fields_stay():
    found = [
        {"object": "Secret hr/db", "action": "created", "body": {"data": {"password": "c2VjcmV0"}}},
        {
            "object": "Secret hr/old",
            "action": "changed",
            "changes": [{"field": "data.token", "before": "YQ==", "after": "Yg=="}],
        },
        {
            "object": "ConfigMap hr/cfg",
            "action": "changed",
            "changes": [{"field": "data.mode", "before": "a", "after": "b"}],
        },
    ]
    shown = redacted(found)
    assert shown[0]["body"] == "(hidden)"
    assert shown[1]["changes"] == [{"field": "data.token", "before": "(hidden)", "after": "(hidden)"}]
    assert shown[2] == found[2]
    assert found[0]["body"] == {"data": {"password": "c2VjcmV0"}}


def test_kinds_the_snapshot_could_not_read_are_marked_incomplete():
    copy = FakeCopy("", "")
    copy.api_paths = {
        "apps/v1 Deployment": ("deployments", True),
        "v1 Secret": ("secrets", True),
        "v1 Pod": ("pods", True),
    }
    mark_unread_kinds(copy, ["deployments.apps", "secrets"])
    assert copy.incomplete_kinds == copy.unread_kinds == {"Deployment", "Secret"}


def test_kinds_m3_never_copies_are_incomplete_too(fake_copy, monkeypatch):
    monkeypatch.setattr(FakeCopy, "api_paths", {"coordination.k8s.io/v1 Lease": ("leases", True)})
    verifier = Verifier(EMPTY, "/bin-dir")
    verifier.start()
    assert verifier.copy.incomplete_kinds == {"Lease"}


@pytest.mark.parametrize("hidden", ["pods", "replicasets.apps", "poddisruptionbudgets.policy"])
def test_a_change_is_blocked_when_m3_could_not_read_a_type_it_counts(fake_copy, monkeypatch, hidden):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(2)))
    command = "kubectl scale deployment geo --replicas=2 -n hr"
    snapshot = geo_app()
    snapshot["unread"] = {"secrets": "forbidden"}
    assert verify(command, snapshot, copy_bin="/bin-dir").decision == "APPROVE"
    snapshot["unread"] = {hidden: "forbidden"}
    verdict = verify(command, snapshot, copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "facts"
    assert "couldn't read " + hidden in verdict.reason


def test_a_command_that_changes_nothing_needs_no_facts(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning([], "kubectl get only reads"))
    snapshot = geo_app()
    snapshot["unread"] = {"pods": "forbidden"}
    assert verify("kubectl get pods -n hr", snapshot, copy_bin="/bin-dir").decision == "APPROVE"


def test_the_effects_step_gets_the_objects_the_copy_refused(fake_copy, monkeypatch):
    seen = []

    def fake_effects(copy, state, command, missing):
        seen.append(sorted(missing))
        return [], ""

    monkeypatch.setattr(verify_module, "effects", fake_effects)
    held = {"Deployment hr/geo": {}, "ReplicaSet hr/geo-1": {}}
    monkeypatch.setattr(FakeCopy, "state", lambda self: held)
    verify("kubectl delete namespace hr", geo_app(), copy_bin="/bin-dir")
    assert seen == [["Pod hr/geo-1-a"]]


# ---- the user's rules ----


def test_a_users_own_rule_in_m3s_format_is_checked_by_z3(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(2)))
    text = '[three-pods]\nabout = "at least 3 pods"\nfor_each = "workload"\nmust_hold = "replicas_after >= 3"'
    rules = Rules()
    rules.checks.update(read_rules(text, "ours.toml"))
    command = "kubectl scale deployment geo --replicas=2 -n hr"
    assert verify(command, geo_app(), copy_bin="/bin-dir").decision == "APPROVE"
    verdict = verify(command, geo_app(), copy_bin="/bin-dir", rules=rules)
    assert verdict.decision == "BLOCK"
    assert verdict.z3_result == "sat"
    assert verdict.stage == "solver"
    assert verdict.violated_invariants == ["three-pods Deployment hr/geo"]
    assert verdict.counterexample["three-pods Deployment hr/geo"]["replicas after"] == 2


def test_a_command_that_breaks_a_users_rule_is_blocked_and_the_rule_is_named(fake_copy, monkeypatch):
    broken = UserRuleBroken(["keep-claims"], "keep-claims: claims are never deleted")
    monkeypatch.setattr(verify_module, "effects", effects_raising(broken))
    verdict = verify("kubectl delete pvc data -n hr", EMPTY, copy_bin="/bin-dir")
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "effects"
    assert verdict.reason == "breaks a user's rule: keep-claims: claims are never deleted"
    assert verdict.violated_invariants == ["user rule keep-claims"]
    assert verdict.z3_result is None


def test_the_users_policies_are_added_to_every_new_copy(fake_copy, monkeypatch):
    added = []
    monkeypatch.setattr(verify_module, "add_user_rules", lambda copy, policies: added.append(policies))
    monkeypatch.setattr(verify_module, "effects", effects_returning([]))
    verify(SCALE, EMPTY, copy_bin="/bin-dir", rules=Rules(policies={"a.yaml": "text"}))
    assert added == [{"a.yaml": "text"}]
    verify(SCALE, EMPTY, copy_bin="/bin-dir")
    assert len(added) == 1


def test_a_switched_off_rule_is_named_in_the_reason(fake_copy, monkeypatch):
    monkeypatch.setattr(verify_module, "effects", effects_returning(replicas_change(0)))
    verdict = verify(SCALE, geo_app(), copy_bin="/bin-dir", rules=Rules(rules_off=["I1"]))
    assert verdict.decision == "APPROVE"
    assert "switched off in the rules file: I1" in verdict.reason
