"""The SREGym executor: which actions may reach the cluster.

M4's handle_action sends an action labelled as a read straight to the executor, without M3.
So the executor must never run a command that is labelled as a read but isn't read-only.
No test here touches a cluster: run_kubectl is replaced by a fake that only records commands.
"""

import pytest

from argus.contracts import GateDecision, ProposedAction, SafetyVerdict
from argus.integrations.sregym import kube
from argus.integrations.sregym.runlog import RunLog
from argus.orchestration.execution import handle_action

READ = "kubectl get pods -n hotel-reservation"
WRITE = "kubectl delete pod geo-1 -n hotel-reservation"


@pytest.fixture
def sent(monkeypatch):
    """The commands that would have reached kubectl."""
    commands = []

    def fake_run_kubectl(command, context, timeout_s=kube.TIMEOUT_S):
        commands.append(command)
        return True, "done"

    monkeypatch.setattr(kube, "run_kubectl", fake_run_kubectl)
    return commands


@pytest.fixture
def log(tmp_path):
    run_log = RunLog(tmp_path / "argus_runlog.jsonl")
    yield run_log
    run_log.close()


def test_a_read_runs(sent, log):
    executor = kube.Executor(kube.SREGYM_CONTEXT, apply_fixes=False, log=log)
    result = executor(ProposedAction(command=READ, is_write=False))
    assert result.executed
    assert sent == [READ]


def test_a_write_labelled_as_a_read_never_runs(sent, log):
    executor = kube.Executor(kube.SREGYM_CONTEXT, apply_fixes=True, log=log)
    result = executor(ProposedAction(command=WRITE, is_write=False))
    assert not result.executed
    assert result.error.startswith("refused")
    assert sent == []


def test_a_write_waits_for_the_safety_catch(sent, log):
    executor = kube.Executor(kube.SREGYM_CONTEXT, apply_fixes=False, log=log)
    result = executor(ProposedAction(command=WRITE, is_write=True))
    assert not result.executed
    assert sent == []


def test_a_write_runs_once_the_catch_is_on(sent, log):
    # M4 calls the executor for a write only after M3 approves it.
    executor = kube.Executor(kube.SREGYM_CONTEXT, apply_fixes=True, log=log)
    result = executor(ProposedAction(command=WRITE, is_write=True))
    assert result.executed
    assert sent == [WRITE]


def test_through_m4_a_write_labelled_as_a_read_never_runs(sent, log):
    gate_calls = []

    def approving_gate(action):
        gate_calls.append(action.command)
        return SafetyVerdict(command=action.command, decision=GateDecision.APPROVE, reason="test")

    executor = kube.Executor(kube.SREGYM_CONTEXT, apply_fixes=True, log=log)
    action = ProposedAction(command=WRITE, is_write=False)
    handled = handle_action(action, gate=approving_gate, executor=executor)
    assert gate_calls == []  # M4 never asks M3 about an action labelled as a read
    assert not handled.execution.executed
    assert sent == []
