from argus.config import Settings
from argus.contracts import GateDecision, ProposedAction
from argus.safety import gate
from argus.safety.effects.cluster_copy import CopyError

# An empty cluster, in the shape effects.cluster_copy.read_snapshot returns.
SNAPSHOT = {"objects": [], "read": [], "unread": {}, "served_by_pods": []}
COMMAND = "kubectl scale deploy geo --replicas=2 -n hr"


def write(command):
    return ProposedAction(command=command, is_write=True)


def test_without_a_snapshot_or_a_kube_context_the_command_is_blocked():
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert "no cluster snapshot" in verdict.reason
    assert verdict.z3_result is None


def test_a_given_snapshot_goes_to_verify():
    verdict = gate.check(write(COMMAND), snapshot=SNAPSHOT, settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert "fail-closed" in verdict.reason
    assert "prefilter" in verdict.timings_ms


def test_the_snapshot_is_read_from_the_kube_context_when_none_is_given(monkeypatch):
    contexts = []

    def fake_read_snapshot(context, run):
        contexts.append(context)
        return SNAPSHOT

    monkeypatch.setattr(gate, "read_snapshot", fake_read_snapshot)
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert contexts == ["kind-kind"]
    assert "fail-closed" in verdict.reason


def test_a_failed_snapshot_read_blocks_the_command(monkeypatch):
    def failing_read_snapshot(context, run):
        raise CopyError("could not list the cluster's resource types: refused")

    monkeypatch.setattr(gate, "read_snapshot", failing_read_snapshot)
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("could not read the cluster snapshot: ")


def test_a_prefilter_rejection_comes_back_with_the_command_byte_exact():
    command = "kubectl get pods | grep geo"
    verdict = gate.check(write(command), snapshot=SNAPSHOT, settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("pre-filter: ")
    assert verdict.command == command
