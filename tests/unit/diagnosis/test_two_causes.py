"""Two causes at once (ARGUS_M2_TWO_CAUSES): two independent guesses, each borne out, are both the answer."""

import json

import pytest

from argus.diagnosis.core.belief import BALANCED, BeliefState, Params
from argus.diagnosis.core.config import FULL_METHOD, PRESETS, DiagnosisConfig, preset
from argus.diagnosis.core.models import DiagContext, Evidence, HypothesisSpec, Repair
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.trajectory import run_logged
from argus.diagnosis.loop.two_causes import borne_out, second_cause
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor
from argus.diagnosis.service import confirmed, to_result

GEO_PODS = "kubectl describe pods -n demo -l app=geo"
USER_EP = "kubectl get endpoints user -n demo"
FRONT = "kubectl get deployment frontend -n demo -o json"
OUTPUTS = {GEO_PODS: "Last State: OOMKilled", USER_EP: "user   <none>", FRONT: "replicas: 1"}
GEO = HypothesisSpec(component="geo", layer="resources", fault="OOMKilled", test=GEO_PODS, confidence=0.5)
USER = HypothesisSpec(
    component="user", layer="k8s-network", fault="selector matches no pods", test=USER_EP, confidence=0.5
)
FRONTEND = HypothesisSpec(
    component="frontend", layer="app-config", fault="env var unset", test=FRONT, confidence=0.2
)
FIRST_ROUND = (GEO, USER, FRONTEND)
GEO_LINE = "geo: OOMKilled now: 1/1 pods not ready; last exit OOMKilled (exit 137, memory limit 64Mi)"
USER_LINE = "user: no endpoints now: the service selects app=usr, which no pod has"


def ctx(links=(), geo_line=GEO_LINE, repairs=None) -> DiagContext:
    """geo crashes from too little memory and user's service selects no pod: two faults, neither causing
    the other."""
    return DiagContext(
        namespace="demo",
        failing=["geo", "user"],
        problems={
            "geo": [("k8s", geo_line.split(": ", 1)[1])],
            "user": [("k8s", USER_LINE.split(": ", 1)[1])],
        },
        links=list(links),
        symptoms=[geo_line, USER_LINE],
        repairs=repairs or {},
    )


class Rounds:
    def __init__(self, *rounds):
        self.rounds = [list(r) for r in rounds]

    def draft(self, ctx, k, tried, next_id):
        specs = self.rounds.pop(0) if self.rounds else []
        return [s.model_copy(update={"id": f"H{next_id + i}"}) for i, s in enumerate(specs)]


def controller(*scores, on=True, rounds=(FIRST_ROUND,), **cfg):
    llm = FakeLLM({"score": [{"verdicts": v} for v in scores]})
    config = DiagnosisConfig(two_causes=on, **cfg)
    return Controller(config, llm=llm, reads=FakeReadExecutor(OUTPUTS), generator=Rounds(*rounds))


def run(*scores, context=None, **kwargs):
    c = controller(*scores, **kwargs)
    return c.run(context or ctx()), c.reads.calls


BOTH = ({"H1": "strong-support"}, {"H2": "strong-support"})  # each guess's own read bears it out


# ---------- the switch ----------


def test_two_causes_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().two_causes is False
    monkeypatch.setenv("ARGUS_M2_TWO_CAUSES", "on")
    assert DiagnosisConfig().two_causes is True
    assert DiagnosisConfig(two_causes=False).two_causes is False
    monkeypatch.setenv("ARGUS_M2_TWO_CAUSES", "both")
    with pytest.raises(ValueError, match="ARGUS_M2_TWO_CAUSES"):
        DiagnosisConfig()


def test_it_is_not_a_preset_flag_so_every_version_gets_it(monkeypatch):
    monkeypatch.setenv("ARGUS_M2_TWO_CAUSES", "on")
    assert "two_causes" not in FULL_METHOD
    assert all("two_causes" not in changes for changes in PRESETS.values())
    assert all(preset(name).two_causes for name in PRESETS)


# ---------- the loop ----------


def test_off_two_faults_split_the_belief_and_m2_ends_unsure():
    result, calls = run(*BOTH, on=False)
    assert calls == [GEO_PODS, USER_EP]
    assert result.report.low_confidence and result.second is None


def test_on_two_independent_guesses_each_borne_out_are_both_the_answer():
    result, calls = run(*BOTH)
    assert calls == [GEO_PODS, USER_EP]  # it stops as soon as the second one is borne out
    assert (result.report.stop_reason, result.report.low_confidence, result.second) == (
        "two causes",
        False,
        "H2",
    )
    assert confirmed(result)


def test_guesses_that_explain_each_other_are_one_cause_not_two():
    for context in (ctx(links=[("geo", "user")]), ctx(geo_line="geo: OOMKilled now; calls to user time out")):
        result, _ = run(*BOTH, context=context)
        assert result.second is None and result.report.stop_reason != "two causes"


def test_a_guess_supported_only_by_another_guesss_read_is_not_borne_out():
    result, calls = run({"H1": "strong-support", "H2": "strong-support"}, {"H2": "neutral"})
    assert calls == [GEO_PODS, USER_EP] and result.second is None


def test_weak_support_alone_is_not_enough():
    result, _ = run({"H1": "strong-support"}, {"H2": "weak-support"})
    assert result.second is None


def test_a_second_cause_found_by_the_explain_all_read_joins_a_first_cause_that_stopped():
    # geo's read settles it alone (frontend refuted); explain-all then reads user, which bears out.
    rounds = ((GEO, FRONTEND), (USER,))
    settles = {"H1": "strong-support", "H2": "strong-refute"}
    gap = {"H1": "neutral", "H3": "strong-support"}
    alone, _ = run(settles, gap, on=False, rounds=rounds, explain_all=True)
    assert alone.report.stop_reason == "confident" and alone.coverage["held"] is True and alone.second is None
    both, calls = run(settles, gap, rounds=rounds, explain_all=True)
    assert calls == [GEO_PODS, USER_EP]
    assert (both.report.stop_reason, both.second) == ("two causes", "H3")
    assert both.belief.belief["H3"] < 0.3  # little belief: a late guess, yet its own read bore it out


# ---------- borne out, and which second cause ----------


def beliefs(
    scores: dict[str, float], *updates: tuple[str, dict[str, str], float], params=None
) -> BeliefState:
    """A belief state after `updates`: (evidence id, verdicts, damp)."""
    bs = BeliefState(params=params or Params())
    bs.init(scores)
    for evidence_id, verdicts, damp in updates:
        bs.update(verdicts, evidence_id, damp)
    return bs


def aimed(*pairs: tuple[str, str]) -> list[Evidence]:
    return [Evidence(id=e, hyp_id=h, command="kubectl get pods", output="", ok=True) for e, h in pairs]


def test_borne_out_needs_its_own_support_no_strong_refute_and_one_strong_supports_worth():
    evidence = aimed(("E1", "H1"), ("E2", "H2"), ("E3", "H1"))
    bs = beliefs({"H1": 1, "H2": 1}, ("E1", {"H1": "strong-support"}, 1), ("E2", {"H1": "strong-refute"}, 1))
    assert not borne_out("H1", bs, evidence)  # refuted outright once
    bs = beliefs({"H1": 1, "H2": 1}, ("E1", {"H1": "weak-support"}, 1), ("E3", {"H1": "weak-support"}, 1))
    assert not borne_out("H1", bs, evidence)  # 1.5 x 1.5 = 2.25: less than one strong-support (4)
    bs = beliefs({"H1": 1, "H2": 1}, ("E1", {"H1": "strong-support"}, 1), ("E3", {"H1": "weak-refute"}, 1))
    assert not borne_out("H1", bs, evidence)  # 4 x 0.5 = 2
    bs = beliefs({"H1": 1, "H2": 1}, ("E2", {"H1": "strong-support"}, 1), ("E1", {"H1": "neutral"}, 1))
    assert not borne_out("H1", bs, evidence)  # its support came from H2's read
    bs = beliefs({"H1": 1, "H2": 1}, ("E2", {"H1": "strong-support"}, 1), ("E1", {"H1": "weak-support"}, 1))
    assert borne_out("H1", bs, evidence)  # its own read supported it, and 4 x 1.5 = 6


def test_a_damped_read_counts_for_less_and_the_bar_follows_the_scale_in_use():
    evidence = aimed(("E1", "H1"))
    assert not borne_out("H1", beliefs({"H1": 1}, ("E1", {"H1": "strong-support"}, 0.5)), evidence)  # 4^0.5
    balanced = Params(lam=dict(BALANCED))
    assert borne_out("H1", beliefs({"H1": 1}, ("E1", {"H1": "strong-support"}, 1), params=balanced), evidence)
    two_weak = (("E1", {"H1": "weak-support"}, 1), ("E1", {"H1": "weak-support"}, 1))  # 2 x 2 = 4 < 5
    assert not borne_out("H1", beliefs({"H1": 1}, *two_weak, params=balanced), evidence)


def hyps(*components: str) -> dict[str, HypothesisSpec]:
    return {
        f"H{i}": GEO.model_copy(update={"id": f"H{i}", "component": c}) for i, c in enumerate(components, 1)
    }


def test_the_top_guess_must_be_borne_out_too():
    bs = beliefs({"H1": 5, "H2": 1}, ("E2", {"H2": "strong-support"}, 1))
    assert bs.ranked()[0][0] == "H1"
    assert second_cause(bs, hyps("geo", "user"), aimed(("E2", "H2")), ctx()) is None


def test_the_most_believed_guess_that_qualifies_is_the_second_cause():
    context = DiagContext(
        namespace="demo",
        failing=["geo", "user", "cart", "rate"],
        problems={c: [("k8s", "x")] for c in ("geo", "user", "cart", "rate")},
        links=[("rate", "geo")],  # rate calls geo: explained by it
    )
    # H1 geo leads; H2 rate (explained by geo), H3 user (only weakly supported), H4 cart: the one.
    updates = (
        ("E1", {"H1": "strong-support"}, 1),
        ("E2", {"H2": "strong-support"}, 1),
        ("E3", {"H3": "weak-support"}, 1),
        ("E4", {"H4": "strong-support"}, 1),
    )
    bs = beliefs({"H1": 8, "H2": 4, "H3": 6, "H4": 1}, *updates)
    evidence = aimed(("E1", "H1"), ("E2", "H2"), ("E3", "H3"), ("E4", "H4"))
    assert [h for h, _ in bs.ranked() if h != "H0"] == ["H1", "H2", "H3", "H4"]
    assert second_cause(bs, hyps("geo", "rate", "user", "cart"), evidence, context) == "H4"
    assert second_cause(bs, hyps("geo", "rate", "user", "geo"), evidence, context) is None  # same component


# ---------- the answer ----------


def scale(component: str) -> Repair:
    return Repair(command=f"kubectl scale deployment {component} -n demo --replicas=1", checked=True, why="x")


def answer(judge: bool):
    context = ctx(repairs={"geo": scale("geo"), "user": scale("user")})
    c = controller(*BOTH)
    result = c.run(context)
    return to_result(result, context, {}, judge_answer=judge), result


def test_the_answer_names_both_causes_and_proposes_a_fix_for_each():
    diagnosis, _ = answer(judge=False)
    top = diagnosis.hypotheses[0]
    assert top.root_cause == f"{GEO.label()}; and, independently, {USER.label()}"
    assert (
        top.evidence[1]
        == f"Second, independent cause ({diagnosis.hypotheses[1].probability:.0%}): {USER.label()}"
    )
    writes = [a.command for a in diagnosis.actions if a.command.startswith("kubectl scale")]
    assert writes == [scale("geo").command, scale("user").command]


def test_for_a_judge_both_causes_are_stated_and_each_ones_facts_come_first():
    diagnosis, _ = answer(judge=True)
    top = diagnosis.hypotheses[0]
    first, second = top.root_cause.split(" Second, independent fault: ")
    assert "geo" in first and "user" not in first
    assert "user" in second and not second.startswith("Unconfirmed")
    assert top.evidence[:2] == [GEO_LINE, USER_LINE]


def test_a_second_fix_that_repeats_the_first_is_not_sent_twice():
    context = ctx(repairs={"geo": scale("geo"), "user": scale("geo")})
    result = controller(*BOTH).run(context)
    diagnosis = to_result(result, context, {})
    assert [a.command for a in diagnosis.actions].count(scale("geo").command) == 1


# ---------- the trajectory ----------


def test_the_trajectory_records_the_switch_and_the_second_cause(tmp_path):
    path = tmp_path / "trajectory.jsonl"
    _, finish = run_logged(controller(*BOTH), ctx(), "r1", path)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["config"]["two_causes"] is True
    assert (finish["stop_reason"], finish["second_cause"], finish["second_component"]) == (
        "two causes",
        "H2",
        "user",
    )
    _, finish = run_logged(controller(*BOTH, on=False), ctx(), "r2", tmp_path / "off.jsonl")
    assert (finish["second_cause"], finish["second_component"]) == (None, None)


def test_a_strong_refute_vetoes_however_much_else_backs_it_and_a_weak_one_does_not():
    evidence = aimed(("E1", "H1"))
    support = ("E1", {"H1": "strong-support"}, 1)
    vetoed = beliefs({"H1": 1}, support, support, support, ("E2", {"H1": "strong-refute"}, 1))  # 6.4
    assert not borne_out("H1", vetoed, evidence)
    doubted = beliefs({"H1": 1}, support, support, ("E2", {"H1": "weak-refute"}, 1))  # 8
    assert borne_out("H1", doubted, evidence)


def test_on_the_balanced_scale_three_weak_supports_are_enough():
    weak = ("E1", {"H1": "weak-support"}, 1)  # 2 x 2 x 2 = 8, at least 5; on the old scale 3.4, under 4
    balanced = Params(lam=dict(BALANCED))
    assert borne_out("H1", beliefs({"H1": 1}, weak, weak, weak, params=balanced), aimed(("E1", "H1")))


def test_of_two_guesses_that_qualify_the_more_believed_is_the_second_cause():
    context = DiagContext(
        namespace="demo",
        failing=["geo", "user", "cart"],
        problems={c: [("k8s", "x")] for c in ("geo", "user", "cart")},
    )
    updates = (
        ("E1", {"H1": "strong-support"}, 1),
        ("E2", {"H2": "strong-support"}, 1),
        ("E3", {"H3": "strong-support"}, 1),
    )
    bs = beliefs({"H1": 8, "H2": 2, "H3": 1}, *updates)
    evidence = aimed(("E1", "H1"), ("E2", "H2"), ("E3", "H3"))
    assert second_cause(bs, hyps("geo", "user", "cart"), evidence, context) == "H2"


def test_for_a_judge_each_cause_gets_two_of_the_first_lines():
    more = [GEO_LINE, "geo: OOMKilled warning x4", "geo: error in its logs now: out of memory", USER_LINE]
    context = ctx(repairs={"geo": scale("geo"), "user": scale("user")}).model_copy(update={"symptoms": more})
    result = controller(*BOTH).run(context)
    top = to_result(result, context, {}, judge_answer=True).hypotheses[0]
    assert top.evidence[:4] == [more[0], more[1], USER_LINE, more[2]]
