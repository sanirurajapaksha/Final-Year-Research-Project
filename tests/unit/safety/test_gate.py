import pytest

from argus.config import Settings
from argus.contracts import GateDecision, ProposedAction, Z3Result
from argus.contracts.safety import Verdict
from argus.safety import gate
from argus.safety.effects.cluster_copy import CopyError


def empty_snapshot():
    """An empty cluster, in the shape effects.cluster_copy.read_snapshot returns."""
    return {"objects": [], "read": [], "unread": {}, "served_by_pods": []}


COMMAND = "kubectl scale deploy geo --replicas=2 -n hr"


def write(command):
    return ProposedAction(command=command, is_write=True)


@pytest.fixture
def no_copy_env(monkeypatch):
    monkeypatch.delenv("ARGUS_M3_COPY_BIN", raising=False)
    monkeypatch.delenv("ARGUS_M3_COPY_WORK", raising=False)


@pytest.fixture
def recorded_verify(monkeypatch):
    """Replaces verify with one that records its arguments and approves."""
    calls = []

    def fake_verify(command, snapshot, **options):
        calls.append({"command": command, "snapshot": snapshot, **options})
        return Verdict(
            command=command,
            decision="APPROVE",
            reason="no rule can break (3 checked)",
            stage="solver",
            z3_result="unsat",
            timings_ms={"prefilter": 0.1},
        )

    monkeypatch.setattr(gate, "verify", fake_verify)
    return calls


def test_without_a_snapshot_or_a_kube_context_the_command_is_blocked():
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert "no cluster snapshot" in verdict.reason
    assert verdict.z3_result is None


def test_a_given_snapshot_without_copy_binaries_is_blocked(no_copy_env):
    verdict = gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert "no copy binaries" in verdict.reason
    assert "prefilter" in verdict.timings_ms


def test_the_settings_and_the_copy_folders_go_to_verify(monkeypatch, recorded_verify):
    monkeypatch.setenv("ARGUS_M3_COPY_BIN", "/opt/m3/bin")
    monkeypatch.setenv("ARGUS_M3_COPY_WORK", "/tmp/m3-work")
    settings = Settings(kube_context="", solver_timeout_s=7.0, solver_memory_mb=256)
    verdict = gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=settings)
    assert recorded_verify[0]["copy_bin"] == "/opt/m3/bin"
    assert recorded_verify[0]["work_dir"] == "/tmp/m3-work"
    assert recorded_verify[0]["solver_timeout_s"] == 7.0
    assert recorded_verify[0]["solver_memory_mb"] == 256
    assert recorded_verify[0]["namespace"] == "default"
    assert verdict.decision is GateDecision.APPROVE
    assert verdict.z3_result is Z3Result.UNSAT
    assert verdict.reason == "no rule can break (3 checked)"


def test_the_snapshot_and_namespace_are_read_from_the_kube_context_when_none_is_given(
    monkeypatch, recorded_verify
):
    contexts = []

    def fake_read_snapshot(context, run):
        contexts.append(context)
        return empty_snapshot()

    def fake_context_namespace(context, run):
        return "hotel-reservation"

    monkeypatch.setattr(gate, "read_snapshot", fake_read_snapshot)
    monkeypatch.setattr(gate, "context_namespace", fake_context_namespace)
    gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert contexts == ["kind-kind"]
    assert recorded_verify[0]["namespace"] == "hotel-reservation"


def test_a_failed_snapshot_read_blocks_the_command(monkeypatch):
    def failing_read_snapshot(context, run):
        raise CopyError("could not list the cluster's resource types: refused")

    monkeypatch.setattr(gate, "read_snapshot", failing_read_snapshot)
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("could not read the cluster snapshot: ")


def test_a_prefilter_rejection_comes_back_with_the_command_byte_exact():
    command = "kubectl get pods | grep geo"
    verdict = gate.check(write(command), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("pre-filter: ")
    assert verdict.command == command
