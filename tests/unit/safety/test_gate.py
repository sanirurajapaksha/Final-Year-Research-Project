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
    monkeypatch.delenv("ARGUS_M3_RULES", raising=False)


@pytest.fixture(autouse=True)
def no_copy_left_over():
    """Each test starts and ends without a running copy."""
    gate.stop_copy()
    yield
    gate.stop_copy()


class FakeVerifier:
    """Stands in for Verifier: records what it was given, and approves."""

    made = []

    def __init__(self, snapshot, copy_bin, work_dir, namespace, rules):
        self.snapshot = snapshot
        self.copy_bin = copy_bin
        self.work_dir = work_dir
        self.namespace = namespace
        self.rules = rules
        self.solver_timeout_s = None
        self.solver_memory_mb = None
        self.checked = []  # the snapshot each command was checked against
        self.stopped = False
        FakeVerifier.made.append(self)

    def check(self, command):
        self.checked.append(self.snapshot)
        return Verdict(
            command=command,
            decision="APPROVE",
            reason="no rule can break (3 checked)",
            stage="solver",
            z3_result="unsat",
            timings_ms={"prefilter": 0.1},
        )

    def stop(self):
        self.stopped = True


@pytest.fixture
def verifiers(monkeypatch):
    FakeVerifier.made = []
    monkeypatch.setattr(gate, "Verifier", FakeVerifier)
    return FakeVerifier.made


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


def test_the_settings_and_the_copy_folders_go_to_the_verifier(monkeypatch, verifiers):
    monkeypatch.setenv("ARGUS_M3_COPY_BIN", "/opt/m3/bin")
    monkeypatch.setenv("ARGUS_M3_COPY_WORK", "/tmp/m3-work")
    settings = Settings(kube_context="", solver_timeout_s=7.0, solver_memory_mb=256)
    verdict = gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=settings)
    assert verifiers[0].copy_bin == "/opt/m3/bin"
    assert verifiers[0].work_dir == "/tmp/m3-work"
    assert verifiers[0].solver_timeout_s == 7.0
    assert verifiers[0].solver_memory_mb == 256
    assert verifiers[0].namespace == "default"
    assert verdict.decision is GateDecision.APPROVE
    assert verdict.z3_result is Z3Result.UNSAT
    assert verdict.reason == "no rule can break (3 checked)"


def test_one_verifier_is_kept_and_gets_each_new_snapshot(verifiers):
    first = empty_snapshot()
    second = empty_snapshot()
    gate.check(write(COMMAND), snapshot=first, settings=Settings(kube_context=""))
    gate.check(write(COMMAND), snapshot=second, settings=Settings(kube_context="", solver_timeout_s=9.0))
    assert len(verifiers) == 1
    assert verifiers[0].checked[0] is first
    assert verifiers[0].checked[1] is second
    assert verifiers[0].solver_timeout_s == 9.0
    assert verifiers[0].stopped is False


def test_another_namespace_or_copy_folder_gets_a_new_verifier(monkeypatch, verifiers):
    snapshot = empty_snapshot()
    gate.check(write(COMMAND), snapshot=snapshot, settings=Settings(kube_context=""))
    gate.check(write(COMMAND), snapshot=dict(snapshot, namespace="hr"), settings=Settings(kube_context=""))
    monkeypatch.setenv("ARGUS_M3_COPY_WORK", "/tmp/another")
    gate.check(write(COMMAND), snapshot=dict(snapshot, namespace="hr"), settings=Settings(kube_context=""))
    assert [v.namespace for v in verifiers] == ["default", "hr", "hr"]
    assert [v.stopped for v in verifiers] == [True, True, False]


def test_the_rules_file_goes_to_the_verifier_and_a_changed_file_gets_a_new_one(
    monkeypatch, verifiers, tmp_path
):
    path = tmp_path / "rules.toml"
    path.write_text('rules_off = ["I5"]', encoding="utf-8")
    monkeypatch.setenv("ARGUS_M3_RULES", str(path))
    settings = Settings(kube_context="")
    gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=settings)
    gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=settings)
    path.write_text('rules_off = ["I4"]', encoding="utf-8")
    gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=settings)
    assert [v.rules.rules_off for v in verifiers] == [["I5"], ["I4"]]
    assert [v.stopped for v in verifiers] == [True, False]


def test_a_wrong_rules_file_blocks_the_command(monkeypatch, verifiers, tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text('rules_off = ["I9"]', encoding="utf-8")
    monkeypatch.setenv("ARGUS_M3_RULES", str(path))
    verdict = gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("M3 isn't working: the rules file: ")
    assert "no built-in rule I9" in verdict.reason
    assert verifiers == []


def test_stop_copy_stops_the_verifier_and_the_next_command_gets_a_new_one(verifiers):
    gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    gate.stop_copy()
    gate.stop_copy()  # a second call does nothing
    gate.check(write(COMMAND), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    assert [v.stopped for v in verifiers] == [True, False]


def test_the_snapshot_and_namespace_are_read_from_the_kube_context_when_none_is_given(monkeypatch, verifiers):
    contexts = []

    def fake_read_snapshot(context, run):
        contexts.append(context)
        return empty_snapshot()

    def fake_context_namespace(context, run):
        return "hotel-reservation"

    monkeypatch.setattr(gate, "read_snapshot", fake_read_snapshot)
    monkeypatch.setattr(gate, "context_namespace", fake_context_namespace)
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert contexts == ["kind-kind"]
    assert verifiers[0].namespace == "hotel-reservation"
    assert "snapshot" in verdict.timings_ms


def test_a_failed_snapshot_read_blocks_the_command(monkeypatch):
    def failing_read_snapshot(context, run):
        raise CopyError("could not list the cluster's resource types: refused")

    monkeypatch.setattr(gate, "read_snapshot", failing_read_snapshot)
    verdict = gate.check(write(COMMAND), settings=Settings(kube_context="kind-kind"))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("M3 isn't working: could not read the cluster snapshot: ")


def test_a_prefilter_rejection_comes_back_with_the_command_byte_exact():
    command = "kubectl get pods | grep geo"
    verdict = gate.check(write(command), snapshot=empty_snapshot(), settings=Settings(kube_context=""))
    assert verdict.decision is GateDecision.BLOCK
    assert verdict.reason.startswith("pre-filter: ")
    assert verdict.command == command
