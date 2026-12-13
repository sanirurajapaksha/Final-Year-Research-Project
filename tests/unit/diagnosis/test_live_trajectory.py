"""ARGUS_M2_TRAJECTORY: diagnose() logs every step of the loop next to the agent's run log."""

import json
import logging

import pytest

from argus.contracts import GateDecision, SafetyVerdict, SemanticContext
from argus.diagnosis.core.config import TRAJECTORY_SWITCH
from argus.diagnosis.loop import trajectory
from argus.diagnosis.loop.trajectory import LIVE_FILE
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor
from argus.diagnosis.service import diagnose, diagnose_report

# frontend calls cart, and cart is the failing service (as in test_service.py).
CONTEXT = SemanticContext(
    services=["frontend", "cart"],
    dependencies=[("frontend", "cart")],
    failing_services=["cart"],
    entry_point="frontend",
)
CART_DEPLOYMENT = "kubectl get deployment cart -n default -o json"
CART_SUPPORTED = {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}


def _fakes() -> tuple[FakeLLM, FakeReadExecutor]:
    """Fresh fakes for one diagnosis: the first read confirms cart."""
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    return llm, FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})


def _diagnose(feedback: list[SafetyVerdict] | None = None):
    llm, reads = _fakes()
    return diagnose(CONTEXT, feedback, llm=llm, reads=reads)


def _lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def run_folder(monkeypatch, tmp_path):
    """SREGym's folder for this run, as the agent sees it in AGENT_LOGS_DIR."""
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    return tmp_path


def test_no_log_unless_switched_on(run_folder):
    _diagnose()
    assert list(run_folder.iterdir()) == []


def test_switched_on_a_live_run_logs_every_step_next_to_the_run_log(monkeypatch, run_folder):
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    _diagnose()
    lines = _lines(run_folder / LIVE_FILE)
    assert len({line["run"] for line in lines}) == 1
    assert [line["event"] for line in lines] == ["start", *["hypothesis"] * 3, "init", "update", "finish"]
    start, read, finish = lines[0], lines[-2], lines[-1]
    assert start["blocked"] == 0 and start["config"]["namespace"] == "default" and start["time"]
    assert read["command"] == CART_DEPLOYMENT and read["tested_component"] == "cart"
    assert (read["tests"], read["leader_verdict"]) == ("leader", "strong-support")
    assert finish["stop_reason"] == "confident"
    assert finish["first_leader_component"] == finish["top_component"] == "cart"
    assert finish["kept_first_leader"] is True  # a right first lead, kept: not anchoring


def test_logging_never_changes_the_diagnosis(monkeypatch, run_folder):
    plain = _diagnose()
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    assert _diagnose() == plain
    assert (run_folder / LIVE_FILE).exists()


def test_each_call_is_its_own_run_and_says_how_many_commands_m3_blocked(monkeypatch, run_folder):
    # In a live run M2 diagnoses once, then again each time M3 blocks a fix.
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    _diagnose()
    blocked = SafetyVerdict(
        command="kubectl rollout restart deployment cart -n default",
        decision=GateDecision.BLOCK,
        reason="test block",
    )
    _diagnose([blocked])
    starts = [line for line in _lines(run_folder / LIVE_FILE) if line["event"] == "start"]
    assert [start["blocked"] for start in starts] == [0, 1]
    assert starts[0]["run"] != starts[1]["run"]


def test_run_by_hand_the_log_goes_to_logs_argus(monkeypatch, tmp_path):
    # No AGENT_LOGS_DIR (outside SREGym): the folder the agent's own run log then uses.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    _diagnose()
    assert (tmp_path / "logs" / "argus" / LIVE_FILE).exists()


def test_the_dashboard_run_is_logged_too(monkeypatch, run_folder):
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    llm, reads = _fakes()
    report = diagnose_report(CONTEXT, llm=llm, reads=reads)
    finish = _lines(run_folder / LIVE_FILE)[-1]
    assert finish["event"] == "finish" and finish["top"] == report["hypotheses"][0]["id"]


# ---------- a broken log costs the log, never the diagnosis ----------


def test_an_unwritable_log_folder_costs_only_the_log(monkeypatch, run_folder, caplog):
    plain = _diagnose()
    taken = run_folder / "taken"
    taken.write_text("a file where the log folder should be")
    monkeypatch.setenv("AGENT_LOGS_DIR", str(taken))
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    with caplog.at_level(logging.WARNING):
        assert _diagnose() == plain
    assert "M2 trajectory not written" in caplog.text


def test_a_bug_in_the_log_costs_only_the_log(monkeypatch, run_folder, caplog):
    plain = _diagnose()
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")

    def broken(*args, **kwargs):
        raise KeyError("H9")

    monkeypatch.setattr(trajectory, "to_events", broken)
    with caplog.at_level(logging.WARNING):
        assert _diagnose() == plain
    assert not (run_folder / LIVE_FILE).exists()  # nothing half written
    assert "M2 trajectory not written" in caplog.text


def test_a_typo_in_the_switch_stops_the_run_before_any_read(monkeypatch):
    monkeypatch.setenv(TRAJECTORY_SWITCH, "onn")
    llm, reads = _fakes()
    with pytest.raises(ValueError, match="ARGUS_M2_TRAJECTORY must be on or off"):
        diagnose(CONTEXT, llm=llm, reads=reads)
    assert reads.calls == []
