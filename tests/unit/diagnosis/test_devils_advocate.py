"""Devil's advocate (ARGUS_M2_DEVILS_ADVOCATE): before its first stop, M2 runs its strongest rival's test."""

import json

import pytest

from argus.diagnosis.core.belief import BeliefState
from argus.diagnosis.core.config import FULL_METHOD, PRESETS, DiagnosisConfig, preset
from argus.diagnosis.core.models import DiagContext, HypothesisSpec
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.trajectory import run_logged
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor

CTX = DiagContext(namespace="demo")  # no candidates: every prior is the guess's own confidence
DEPLOYMENT = "kubectl get deployment frontend -n demo -o json"
ENDPOINTS = "kubectl get endpoints frontend -n demo"
PODS = "kubectl describe pods -n demo -l app=frontend"
CART = "kubectl get deployment cart -n demo -o json"
OUTPUTS = {
    DEPLOYMENT: "env: CART_ADDR missing",
    ENDPOINTS: "frontend   <none>",
    PODS: "Status: Running",
    CART: "replicas: 1",
}
ENV = HypothesisSpec(
    component="frontend", layer="app-config", fault="CART_ADDR unset", test=DEPLOYMENT, confidence=0.6
)
SELECTOR = HypothesisSpec(
    component="frontend",
    layer="k8s-network",
    fault="selector matches no pods",
    test=ENDPOINTS,
    confidence=0.3,
)
CRASH = HypothesisSpec(
    component="frontend", layer="resources", fault="pods crash-loop", test=PODS, confidence=0.1
)
CART_DOWN = HypothesisSpec(component="cart", layer="dependency", fault="cart is down", test=CART)
FIRST_ROUND = (ENV, SELECTOR, CRASH)  # H1 0.51, H2 0.255, H3 0.085, H0 0.15

# H1's own read backs H1 and refutes both rivals: without the check, M2 stops right there (H1 0.92).
SETTLES = {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}
RIVAL_FAILS = {"H1": "neutral", "H2": "strong-refute"}
RIVAL_HOLDS = {"H1": "weak-refute", "H2": "strong-support"}


class Rounds:
    """Drafts the given guesses, one tuple per round, then nothing."""

    def __init__(self, *rounds):
        self.rounds = [list(r) for r in rounds]

    def draft(self, ctx, k, tried, next_id):
        specs = self.rounds.pop(0) if self.rounds else []
        return [s.model_copy(update={"id": f"H{next_id + i}"}) for i, s in enumerate(specs)]


def controller(*scores, on=True, rounds=(FIRST_ROUND,), reads=None, **cfg):
    llm = FakeLLM({"score": [{"verdicts": v} for v in scores]})
    config = DiagnosisConfig(devils_advocate=on, **cfg)
    return Controller(config, llm=llm, reads=reads or FakeReadExecutor(OUTPUTS), generator=Rounds(*rounds))


def run(*scores, **kwargs):
    c = controller(*scores, **kwargs)
    return c.run(CTX), c.reads.calls, c.llm


# ---------- the switch ----------


def test_devils_advocate_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().devils_advocate is False
    monkeypatch.setenv("ARGUS_M2_DEVILS_ADVOCATE", "on")
    assert DiagnosisConfig().devils_advocate is True
    assert DiagnosisConfig(devils_advocate=False).devils_advocate is False  # code wins


def test_a_typo_in_the_switch_stops_the_run(monkeypatch):
    monkeypatch.setenv("ARGUS_M2_DEVILS_ADVOCATE", "yes please")
    with pytest.raises(ValueError, match="ARGUS_M2_DEVILS_ADVOCATE"):
        DiagnosisConfig()


def test_it_is_not_a_preset_flag_so_every_version_gets_it(monkeypatch):
    monkeypatch.setenv("ARGUS_M2_DEVILS_ADVOCATE", "on")
    assert "devils_advocate" not in FULL_METHOD
    assert all("devils_advocate" not in changes for changes in PRESETS.values())
    assert all(preset(name).devils_advocate for name in PRESETS)


# ---------- revive ----------


def test_revive_puts_a_pruned_hypothesis_back_in_play_at_its_belief():
    bs = BeliefState()
    bs.init({"H1": 1.0, "H2": 1.0})
    bs.update({"H2": "strong-refute"}, "E1")
    bs.update({"H2": "strong-refute"}, "E2")
    assert bs.status["H2"] == "pruned"
    low = bs.belief["H2"]
    bs.revive("H2")
    assert bs.status["H2"] == "active" and bs.belief["H2"] == low
    assert bs.history[-1] == {"event": "revive", "belief": bs.belief, "status": bs.status, "revived": "H2"}
    bs.update({"H2": "strong-support"}, "E3")  # in play, so the read counts for it...
    assert bs.belief["H2"] > low
    assert bs.status["H2"] == "pruned"  # ...but one support leaves it under eps: pruned again


def test_reviving_what_is_not_pruned_changes_nothing():
    bs = BeliefState()
    bs.init({"H1": 1.0})
    before = [dict(s) for s in bs.history]
    for h in ("H1", "H0", "H9"):  # active, H0, unknown
        bs.revive(h)
    assert bs.history == before and bs.status == {"H1": "active", "H0": "active"}


# ---------- the loop ----------


def test_off_m2_stops_on_the_read_that_settles_it():
    result, calls, _ = run(SETTLES, on=False)
    assert result.report.stop_reason == "confident" and calls == [DEPLOYMENT]
    assert result.challenge is None


def test_on_m2_first_runs_its_strongest_rivals_test_and_stops_when_the_rival_fails():
    result, calls, llm = run(SETTLES, RIVAL_FAILS)
    assert calls == [DEPLOYMENT, ENDPOINTS]  # after H1, M2 believes H2 most
    assert result.evidence[1].hyp_id == "H2"
    assert set(llm.prompts[1][1]["hypotheses"]) == {"H1", "H2"}  # H2 was pruned, yet graded on its read
    assert result.report.stop_reason == "confident" and not result.report.low_confidence
    assert result.challenge == {
        "leader": "H1",
        "rival": "H2",
        "evidence": "E2",
        "leader_after": "H1",
        "held": True,
    }


def test_a_rival_that_holds_up_keeps_m2_from_a_confident_answer():
    result, calls, _ = run(SETTLES, RIVAL_HOLDS)
    assert [s["revived"] for s in result.belief.history if s["event"] == "revive"] == ["H2"]
    assert result.belief.status["H2"] == "active"  # its own read lifted it back above eps
    assert result.challenge == {
        "leader": "H1",
        "rival": "H2",
        "evidence": "E2",
        "leader_after": "H1",
        "held": False,
    }
    assert calls == [DEPLOYMENT, ENDPOINTS]
    # H1 still leads, but under the bar: with nothing left to test, M2 says it isn't sure.
    assert result.report.stop_reason == "out of hypotheses" and result.report.low_confidence


def test_a_rival_its_own_read_puts_far_ahead_becomes_the_answer():
    # No H0 and two guesses: H1's read puts H1 at 0.86, a stop; H2's own read then puts H2 at 0.87.
    rounds = ((ENV, SELECTOR.model_copy(update={"confidence": 0.4})),)
    result, calls, _ = run(
        {"H1": "strong-support"}, {"H1": "strong-refute", "H2": "strong-support"}, rounds=rounds, use_h0=False
    )
    assert result.challenge == {
        "leader": "H1",
        "rival": "H2",
        "evidence": "E2",
        "leader_after": "H2",
        "held": False,
    }
    assert result.report.stop_reason == "confident" and result.belief.ranked()[0][0] == "H2"


def test_the_check_runs_once():
    # The rival held up, so M2 drafted H4 and stopped on its read: no second check (H3's test never ran).
    second = {"H1": "strong-support", "H4": "strong-refute"}
    result, calls, _ = run(SETTLES, RIVAL_HOLDS, second, rounds=(FIRST_ROUND, (CART_DOWN,)))
    assert calls == [DEPLOYMENT, ENDPOINTS, CART]
    assert result.report.stop_reason == "confident" and result.challenge["rival"] == "H2"
    assert sum(1 for s in result.belief.history if s["event"] == "revive") == 1


def test_with_every_rivals_test_already_run_it_stops_without_another_read():
    result, calls, _ = run({}, {}, SETTLES)
    assert calls == [DEPLOYMENT, ENDPOINTS, PODS]
    assert result.report.stop_reason == "confident" and result.challenge is None


def test_a_rival_whose_test_already_ran_for_another_guess_is_passed_over():
    same_read = SELECTOR.model_copy(update={"test": DEPLOYMENT})  # H2's test is H1's, which already ran
    result, calls, _ = run(SETTLES, {"H3": "strong-refute"}, rounds=((ENV, same_read, CRASH),))
    assert calls == [DEPLOYMENT, PODS] and result.challenge["rival"] == "H3"


def test_the_check_reads_a_rival_never_the_leader():
    # H1 (selector) goes first, and its read puts H2 (env) in the lead before H2's own test has run.
    rounds = (
        (SELECTOR.model_copy(update={"confidence": 0.6}), ENV.model_copy(update={"confidence": 0.3}), CRASH),
    )
    turn = {"H1": "strong-refute", "H2": "strong-support", "H3": "strong-refute"}
    result, calls, _ = run(turn, {"H3": "strong-refute"}, rounds=rounds)
    assert result.challenge["leader"] == "H2" and result.challenge["rival"] == "H3"  # H1's test already ran
    assert calls == [ENDPOINTS, PODS]


def test_with_the_read_budget_spent_it_stops_without_the_check():
    result, calls, _ = run(SETTLES, max_reads=1)
    assert calls == [DEPLOYMENT] and result.report.stop_reason == "confident" and result.challenge is None


def test_the_last_read_of_the_budget_can_be_the_check():
    result, calls, _ = run(SETTLES, RIVAL_FAILS, max_reads=2)
    assert calls == [DEPLOYMENT, ENDPOINTS] and result.challenge["held"] is True


class SlowRival(FakeReadExecutor):
    """The rival's read takes longer than the whole time budget."""

    def __init__(self, clock):
        super().__init__(OUTPUTS)
        self.clock = clock

    def run(self, command):
        if command == ENDPOINTS:
            self.clock["now"] += 2
        return super().run(command)


def slow_rival(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("argus.diagnosis.loop.controller.time.monotonic", lambda: clock["now"])
    return controller(SETTLES, RIVAL_FAILS, reads=SlowRival(clock), wall_clock_s=1)


def test_a_check_that_runs_out_of_time_is_left_unjudged(monkeypatch):
    c = slow_rival(monkeypatch)
    result = c.run(CTX)
    assert result.report.stop_reason == "budget" and result.report.low_confidence  # never "confident"
    assert result.challenge == {
        "leader": "H1",
        "rival": "H2",
        "evidence": "E2",
        "leader_after": None,
        "held": None,
    }
    assert c.llm.usage["calls"] == 1  # the rival's read was never sent for grading


# ---------- the trajectory ----------


def logged(c, tmp_path):
    path = tmp_path / "trajectory.jsonl"
    result, finish = run_logged(c, CTX, "r1", path)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return result, lines, [line["event"] for line in lines], finish


def test_the_trajectory_shows_the_revive_and_the_check_just_after_its_read(tmp_path):
    result, lines, events, finish = logged(controller(SETTLES, RIVAL_HOLDS), tmp_path)
    assert lines[0]["config"]["devils_advocate"] is True
    i = events.index("revive")
    assert lines[i]["revived"] == "H2" and lines[i]["leader"] == "H1"
    assert events[i + 1] == "update" and lines[i + 1]["evidence"] == "E2" and lines[i + 1]["tests"] == "rival"
    assert lines[i + 2] == {"run": "r1", "event": "devils_advocate", **result.challenge}
    assert events.count("devils_advocate") == 1
    assert finish["challenged_rival"] == "H2" and finish["challenge_held"] is False


def test_a_check_that_ran_out_of_time_is_still_logged(tmp_path, monkeypatch):
    result, lines, events, finish = logged(slow_rival(monkeypatch), tmp_path)
    assert events.count("devils_advocate") == 1 and events.index("devils_advocate") > events.index("revive")
    assert lines[events.index("devils_advocate")]["held"] is None
    assert finish["challenged_rival"] == "H2" and finish["challenge_held"] is None


def test_without_the_check_the_trajectory_says_so(tmp_path):
    _, lines, events, finish = logged(controller(SETTLES, on=False), tmp_path)
    assert lines[0]["config"]["devils_advocate"] is False
    assert "devils_advocate" not in events and "revive" not in events
    assert finish["challenged_rival"] is None and finish["challenge_held"] is None
